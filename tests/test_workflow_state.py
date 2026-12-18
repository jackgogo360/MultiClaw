from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import insert, select, text, update
from sqlalchemy.engine import make_url
from starlette.requests import Request

from alembic import command
from multiclaw.api.dependencies import tenant_context
from multiclaw.auth.models import UserRecord
from multiclaw.cli import alembic_config
from multiclaw.config import DatabaseSettings, Settings
from multiclaw.events import EventRouter, EventScope
from multiclaw.memory import MemoryEntry
from multiclaw.planner import PlanDraft, PlanDraftStep, PlanTriggerMode
from multiclaw.storage import Database
from multiclaw.storage.repositories.workflow import WorkflowRepository
from multiclaw.storage.schema import (
    agent_runs,
    approval_requests,
    execution_checkpoints,
    tool_executions,
)
from multiclaw.storage.uow import AuthUnitOfWork, TenantUnitOfWork
from multiclaw.tenancy import TenantContext
from multiclaw.workflow.coordinator import PostCommitEventQueue, WorkflowCoordinator
from multiclaw.workflow.models import (
    LEGAL_RUN_TRANSITIONS,
    PHASE_PAYLOADS,
    ApprovalRecord,
    ApprovalStatus,
    CheckpointPhase,
    CorruptCheckpointError,
    ExecutionStatus,
    InvalidTransitionError,
    PlanAwaitingApprovalPayload,
    PlanReplanRequiredPayload,
    PlanStepReadyPayload,
    RunLease,
    RunStartedPayload,
    RunStatus,
    StaleFenceError,
    TenantRunQuotaError,
    VersionConflictError,
)
from multiclaw.workflow.recovery import validate_phase_payload

sys.path.insert(0, str(Path(__file__).resolve().parent))

from database_fixtures import _ORIGINAL_TEST_MYSQL_URL


def _sqlite_url(tmp_path: Path) -> str:
    return f"sqlite+aiosqlite:///{tmp_path / 'workflow-state.db'}"


async def _upgrade_database(url: str) -> Database:
    await asyncio.to_thread(command.upgrade, alembic_config(database_url=url), "head")
    driver: Literal["mysql", "sqlite"] = (
        "mysql" if url.startswith("mysql+aiomysql://") else "sqlite"
    )
    return Database.create(DatabaseSettings(driver=driver, url=url))


@pytest.fixture(params=("sqlite", "mysql"))
async def workflow_database(request, tmp_path):
    if request.param == "mysql":
        base_url = _ORIGINAL_TEST_MYSQL_URL or os.getenv("MULTICLAW_TEST_MYSQL_URL")
        if not base_url:
            pytest.skip("MULTICLAW_TEST_MYSQL_URL is not configured")
        admin_database = Database.create(DatabaseSettings(driver="mysql", url=base_url))
        schema_name = f"multiclaw_wf_{uuid4().hex[:12]}"
        temporary_url = make_url(base_url).set(database=schema_name).render_as_string(hide_password=False)
        try:
            async with admin_database.write_transaction() as conn:
                await conn.execute(text(f"CREATE DATABASE `{schema_name}` CHARACTER SET utf8mb4"))
            database = await _upgrade_database(temporary_url)
            try:
                yield database
            finally:
                await database.dispose()
        finally:
            async with admin_database.write_transaction() as conn:
                await conn.execute(text(f"DROP DATABASE IF EXISTS `{schema_name}`"))
            await admin_database.dispose()
        return

    database = await _upgrade_database(_sqlite_url(tmp_path))
    try:
        yield database
    finally:
        await database.dispose()


async def _seed_user(database: Database, email: str) -> tuple[str, str]:
    async with AuthUnitOfWork(database) as uow:
        user = await uow.users.create_user_with_default_workspace(email)
        assert user.default_workspace_id is not None
        return user.id, user.default_workspace_id


async def _create_run_context(database: Database, suffix: str = "") -> TenantContext:
    tenant_id, workspace_id = await _seed_user(database, f"workflow{suffix}@example.com")
    context = TenantContext(tenant_id=tenant_id, workspace_id=workspace_id)
    async with TenantUnitOfWork(database, context) as uow:
        session = await uow.sessions.create(title="Workflow Session")
    return context.for_run(session.id, str(uuid4()))


def _plan_draft() -> PlanDraft:
    return PlanDraft(
        objective="Deliver the workflow change",
        constraints=[],
        generation_reason="The run crosses a durable boundary.",
        steps=[
            PlanDraftStep(
                logical_step_key="implement",
                title="Implement",
                description="Implement the change.",
                expected_outcome="The change is complete.",
            )
        ],
    )


async def _create_plan_for_run(
    database: Database,
    context: TenantContext,
) -> tuple[str, str]:
    plan_id = str(uuid4())
    async with TenantUnitOfWork(database, context) as uow:
        source = await uow.memory.save(
            MemoryEntry(
                content="Deliver the workflow change",
                type="chat_message",
                role="user",
                turn_index=1,
            )
        )
        plan = await uow.plans.for_context(context).create(
            plan_id=plan_id,
            source_message_id=source.id,
            trigger_mode=PlanTriggerMode.EXPLICIT,
            draft=_plan_draft(),
        )
    return plan_id, plan.current.content_digest


async def _append_plan_version(
    database: Database,
    context: TenantContext,
    plan_id: str,
) -> str:
    async with TenantUnitOfWork(database, context) as uow:
        current = await uow.plans.for_context(context).get(plan_id)
        assert current is not None
        revised = await uow.plans.for_context(context).append_version(
            plan_id=plan_id,
            expected_version=current.aggregate_version,
            draft=_plan_draft(),
            parent_version=current.current_version,
            revision_feedback="Revise workflow test Plan",
            supersedes={
                step.logical_step_key: step.step_id
                for step in current.current.steps
            },
        )
    return revised.current.content_digest


def _plan_step_ready_data(
    context: TenantContext,
    plan_id: str,
    plan_digest: str,
) -> dict[str, Any]:
    return {
        "run_id": str(context.run_id),
        "plan_id": plan_id,
        "plan_version": 1,
        "plan_digest": plan_digest,
        "step_id": str(uuid4()),
        "step_run_id": str(uuid4()),
        "attempt": 1,
        "execution_cursor": "dispatch_step",
        "cursor": "dispatch_step",
    }


async def _start_plan_checkpoint_run(
    database: Database,
    *,
    suffix: str,
) -> tuple[TenantContext, WorkflowCoordinator, RunLease, str, str]:
    context = await _create_run_context(database, suffix=suffix)
    plan_id, plan_digest = await _create_plan_for_run(database, context)
    coordinator = _coordinator(database)
    lease = await coordinator.start_plan_run_with_checkpoint(
        context,
        "runtime-plan",
        plan_id=plan_id,
        plan_version=1,
        plan_digest=plan_digest,
    )
    return context, coordinator, lease, plan_id, plan_digest


def _coordinator(database: Database, settings: Settings | None = None) -> WorkflowCoordinator:
    return WorkflowCoordinator(database, settings=settings or Settings(_config_file="/nonexistent"))


async def _expire_lease_with_db_clock(database: Database, context: TenantContext) -> None:
    async with database.write_transaction() as conn:
        await conn.execute(
            update(agent_runs)
            .where(
                agent_runs.c.tenant_id == context.tenant_id,
                agent_runs.c.workspace_id == context.workspace_id,
                agent_runs.c.session_id == context.session_id,
                agent_runs.c.run_id == context.run_id,
            )
            .values(lease_expires_at=database.dialect.db_now_ms() - 1)
        )


async def _seed_execution(
    database: Database,
    lease: RunLease,
    *,
    status: ExecutionStatus | str,
    approval_id: str | None = None,
) -> str:
    execution_id = str(uuid4())
    execution_status = status.value if isinstance(status, ExecutionStatus) else status
    async with database.write_transaction() as conn:
        await conn.execute(
            insert(tool_executions).values(
                execution_id=execution_id,
                tenant_id=lease.context.tenant_id,
                workspace_id=lease.context.workspace_id,
                session_id=lease.context.session_id,
                run_id=lease.context.run_id,
                approval_id=approval_id,
                tool_call_id=f"call-{execution_id}",
                tool_name="echo",
                tool_kind="builtin",
                execution_status=execution_status,
                recovery_strategy="idempotent_retry",
                idempotency_key=None,
                input_payload_json="{}",
                input_hash="0" * 64,
                external_request_id=None,
                result_ref=None,
                result_digest=None,
                schema_version=1,
                version=1,
                created_at=database.dialect.db_now_ms(),
                updated_at=database.dialect.db_now_ms(),
                finished_at=None,
            )
        )
    return execution_id


async def _fetch_execution_state(
    database: Database,
    lease: RunLease,
    execution_id: str,
) -> tuple[str, int]:
    async with database.connect() as conn:
        result = await conn.execute(
            select(
                tool_executions.c.execution_status,
                tool_executions.c.version,
            ).where(
                tool_executions.c.tenant_id == lease.context.tenant_id,
                tool_executions.c.workspace_id == lease.context.workspace_id,
                tool_executions.c.session_id == lease.context.session_id,
                tool_executions.c.run_id == lease.context.run_id,
                tool_executions.c.execution_id == execution_id,
            )
        )
        row = result.mappings().one()
    return str(row["execution_status"]), int(row["version"])


async def _checkpoint_rows(database: Database, context: TenantContext) -> list[dict[str, object]]:
    async with database.connect() as conn:
        result = await conn.execute(
            select(
                execution_checkpoints.c.phase,
                execution_checkpoints.c.checkpoint_seq,
                execution_checkpoints.c.payload_json,
            )
            .where(
                execution_checkpoints.c.tenant_id == context.tenant_id,
                execution_checkpoints.c.workspace_id == context.workspace_id,
                execution_checkpoints.c.session_id == context.session_id,
                execution_checkpoints.c.run_id == context.run_id,
            )
            .order_by(execution_checkpoints.c.checkpoint_seq.asc())
        )
        rows = result.mappings().all()
    return [
        {
            "phase": str(row["phase"]),
            "checkpoint_seq": int(row["checkpoint_seq"]),
            "payload": json.loads(str(row["payload_json"])),
        }
        for row in rows
    ]


@dataclass(slots=True, frozen=True)
class SeededApproval:
    context: TenantContext
    approval_id: str
    version: int


async def _seed_approval(
    database: Database,
    *,
    expires_offset_ms: int = 60_000,
) -> SeededApproval:
    context = await _create_run_context(database, suffix="-approval")
    lease = await _coordinator(database).start_run(context, "runtime-approval")
    approval_id = str(uuid4())
    async with database.write_transaction() as conn:
        await conn.execute(
            insert(approval_requests).values(
                approval_id=approval_id,
                tenant_id=context.tenant_id,
                workspace_id=context.workspace_id,
                session_id=context.session_id,
                run_id=context.run_id,
                tool_call_id=f"call-{approval_id}",
                approval_status=ApprovalStatus.AWAITING_USER.value,
                requested_at=database.dialect.db_now_ms(),
                resolved_at=None,
                expires_at=database.dialect.db_now_ms() + expires_offset_ms,
                version=1,
            )
        )
    await _coordinator(database).heartbeat(lease)
    return SeededApproval(context=context, approval_id=approval_id, version=1)


async def _decide(
    database: Database,
    approval: SeededApproval,
    *,
    approved: bool,
    version: int,
) -> ApprovalRecord:
    return await _coordinator(database).decide_approval(
        approval.context,
        approval.approval_id,
        approved=approved,
        version=version,
    )


@pytest.mark.asyncio
async def test_stale_runtime_cannot_write_after_lease_takeover(workflow_database: Database):
    run_context = await _create_run_context(workflow_database, suffix="-stale")

    first = await _coordinator(workflow_database).start_run(run_context, "runtime-1")
    await _expire_lease_with_db_clock(workflow_database, run_context)

    second = await _coordinator(workflow_database).acquire_run(run_context, "runtime-2")

    assert second.fencing_token == first.fencing_token + 1
    with pytest.raises(StaleFenceError):
        await _coordinator(workflow_database).heartbeat(first)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "terminal_status",
    (
        RunStatus.COMPLETED,
        RunStatus.FAILED_TERMINAL,
        RunStatus.CANCELLED,
        RunStatus.BLOCKED_CORRUPT,
        RunStatus.BLOCKED_INCOMPATIBLE,
    ),
)
async def test_terminal_run_cannot_be_reacquired_after_lease_expiry(
    workflow_database: Database,
    terminal_status: RunStatus,
):
    run_context = await _create_run_context(
        workflow_database,
        suffix=f"-terminal-takeover-{terminal_status.value}",
    )

    lease = await _coordinator(workflow_database).start_run(run_context, "runtime-1")
    await _coordinator(workflow_database).finish_run(lease, terminal_status)
    before = await _coordinator(workflow_database).get_run(run_context)
    assert before is not None

    await _expire_lease_with_db_clock(workflow_database, run_context)

    with pytest.raises(InvalidTransitionError):
        await _coordinator(workflow_database).acquire_run(run_context, "runtime-2")

    after = await _coordinator(workflow_database).get_run(run_context)
    assert after is not None
    assert after.lease_owner == before.lease_owner
    assert after.fencing_token == before.fencing_token
    assert after.version == before.version
    assert after.status is terminal_status


@pytest.mark.asyncio
async def test_heartbeat_requires_current_fence_owner(workflow_database: Database):
    run_context = await _create_run_context(workflow_database, suffix="-heartbeat")

    lease = await _coordinator(workflow_database).start_run(run_context, "runtime-1")

    with pytest.raises(StaleFenceError):
        await _coordinator(workflow_database).heartbeat(
            RunLease(
                context=lease.context,
                lease_owner="runtime-2",
                fencing_token=lease.fencing_token,
                version=lease.version,
                lease_expires_at=lease.lease_expires_at,
            )
        )


@pytest.mark.asyncio
async def test_run_cannot_complete_with_nonterminal_execution(workflow_database: Database):
    run_context = await _create_run_context(workflow_database, suffix="-terminal")

    lease = await _coordinator(workflow_database).start_run(run_context, "runtime")
    await _seed_execution(workflow_database, lease, status=ExecutionStatus.EXECUTING)

    with pytest.raises(InvalidTransitionError):
        await _coordinator(workflow_database).finish_run(lease, RunStatus.COMPLETED)


@pytest.mark.asyncio
async def test_terminal_run_is_immutable(workflow_database: Database):
    run_context = await _create_run_context(workflow_database, suffix="-immutable")

    lease = await _coordinator(workflow_database).start_run(run_context, "runtime")
    finished = await _coordinator(workflow_database).finish_run(lease, RunStatus.COMPLETED)

    with pytest.raises(InvalidTransitionError):
        await _coordinator(workflow_database).finish_run(finished, RunStatus.CANCELLED)


@pytest.mark.asyncio
async def test_version_cas_allows_exactly_one_concurrent_approval_decision(workflow_database: Database):
    approval = await _seed_approval(workflow_database)

    results = await asyncio.gather(
        _decide(workflow_database, approval, approved=True, version=approval.version),
        _decide(workflow_database, approval, approved=False, version=approval.version),
        return_exceptions=True,
    )

    assert sum(isinstance(result, ApprovalRecord) for result in results) == 1
    assert sum(isinstance(result, VersionConflictError) for result in results) == 1


@pytest.mark.asyncio
async def test_expired_approval_cannot_be_decided(workflow_database: Database):
    approval = await _seed_approval(workflow_database, expires_offset_ms=-1)

    with pytest.raises(InvalidTransitionError):
        await _decide(workflow_database, approval, approved=True, version=approval.version)

    async with workflow_database.connect() as conn:
        persisted = (
            await conn.execute(
                select(
                    approval_requests.c.approval_status,
                    approval_requests.c.version,
                    approval_requests.c.resolved_at,
                ).where(
                    approval_requests.c.tenant_id == approval.context.tenant_id,
                    approval_requests.c.workspace_id == approval.context.workspace_id,
                    approval_requests.c.session_id == approval.context.session_id,
                    approval_requests.c.run_id == approval.context.run_id,
                    approval_requests.c.approval_id == approval.approval_id,
                )
            )
        ).mappings().one()

    assert persisted["approval_status"] == ApprovalStatus.EXPIRED.value
    assert persisted["version"] == approval.version + 1
    assert persisted["resolved_at"] is not None


@pytest.mark.asyncio
async def test_execution_without_approval_fk_can_start(workflow_database: Database):
    run_context = await _create_run_context(workflow_database, suffix="-optional-approval")
    lease = await _coordinator(workflow_database).start_run(run_context, "runtime")

    execution_id = await _seed_execution(
        workflow_database,
        lease,
        status=ExecutionStatus.NOT_STARTED,
        approval_id=None,
    )

    async with workflow_database.connect() as conn:
        persisted = await conn.execute(
            select(tool_executions.c.approval_id).where(
                tool_executions.c.tenant_id == run_context.tenant_id,
                tool_executions.c.workspace_id == run_context.workspace_id,
                tool_executions.c.session_id == run_context.session_id,
                tool_executions.c.run_id == run_context.run_id,
                tool_executions.c.execution_id == execution_id,
            )
        )

    assert persisted.scalar_one() is None


@pytest.mark.asyncio
async def test_execution_transition_rejects_illegal_source_target_pair(workflow_database: Database):
    run_context = await _create_run_context(workflow_database, suffix="-exec-illegal")
    lease = await _coordinator(workflow_database).start_run(run_context, "runtime")
    execution_id = await _seed_execution(workflow_database, lease, status=ExecutionStatus.EXECUTING)

    with pytest.raises(InvalidTransitionError):
        await _coordinator(workflow_database).transition_execution(
            lease,
            execution_id,
            expected_status=ExecutionStatus.EXECUTING,
            expected_version=1,
            target=ExecutionStatus.REPLAYING,
        )


@pytest.mark.asyncio
async def test_execution_transition_updates_under_current_lease(workflow_database: Database):
    run_context = await _create_run_context(workflow_database, suffix="-exec-green")
    lease = await _coordinator(workflow_database).start_run(run_context, "runtime")
    execution_id = await _seed_execution(workflow_database, lease, status=ExecutionStatus.NOT_STARTED)

    lease = await _coordinator(workflow_database).transition_execution(
        lease,
        execution_id,
        expected_status=ExecutionStatus.NOT_STARTED,
        expected_version=1,
        target=ExecutionStatus.REPLAYING,
    )
    assert await _fetch_execution_state(workflow_database, lease, execution_id) == (
        ExecutionStatus.REPLAYING.value,
        2,
    )

    lease = await _coordinator(workflow_database).transition_execution(
        lease,
        execution_id,
        expected_status=ExecutionStatus.REPLAYING,
        expected_version=2,
        target=ExecutionStatus.EXECUTING,
    )
    assert await _fetch_execution_state(workflow_database, lease, execution_id) == (
        ExecutionStatus.EXECUTING.value,
        3,
    )


@pytest.mark.asyncio
async def test_execution_transition_detects_version_conflict(workflow_database: Database):
    run_context = await _create_run_context(workflow_database, suffix="-exec-version")
    lease = await _coordinator(workflow_database).start_run(run_context, "runtime")
    execution_id = await _seed_execution(workflow_database, lease, status=ExecutionStatus.NOT_STARTED)

    with pytest.raises(VersionConflictError):
        await _coordinator(workflow_database).transition_execution(
            lease,
            execution_id,
            expected_status=ExecutionStatus.NOT_STARTED,
            expected_version=2,
            target=ExecutionStatus.REPLAYING,
        )


@pytest.mark.asyncio
async def test_stale_lease_blocks_execution_transition_after_takeover(workflow_database: Database):
    run_context = await _create_run_context(workflow_database, suffix="-exec-stale")
    first = await _coordinator(workflow_database).start_run(run_context, "runtime-1")
    execution_id = await _seed_execution(workflow_database, first, status=ExecutionStatus.NOT_STARTED)
    await _expire_lease_with_db_clock(workflow_database, run_context)
    current = await _coordinator(workflow_database).acquire_run(run_context, "runtime-2")

    with pytest.raises(StaleFenceError):
        await _coordinator(workflow_database).transition_execution(
            first,
            execution_id,
            expected_status=ExecutionStatus.NOT_STARTED,
            expected_version=1,
            target=ExecutionStatus.REPLAYING,
        )

    current = await _coordinator(workflow_database).transition_execution(
        current,
        execution_id,
        expected_status=ExecutionStatus.NOT_STARTED,
        expected_version=1,
        target=ExecutionStatus.REPLAYING,
    )
    assert current.version >= 2


@pytest.mark.asyncio
async def test_checkpoint_insert_requires_current_lease(workflow_database: Database):
    run_context = await _create_run_context(workflow_database, suffix="-checkpoint")
    first = await _coordinator(workflow_database).start_run(run_context, "runtime-1")
    await _expire_lease_with_db_clock(workflow_database, run_context)
    current = await _coordinator(workflow_database).acquire_run(run_context, "runtime-2")

    with pytest.raises(StaleFenceError):
        await _coordinator(workflow_database).write_checkpoint(
            first,
            checkpoint_id=str(uuid4()),
            checkpoint_seq=1,
            phase="run",
            payload_json="{}",
            payload_hash="1" * 64,
            schema_version=1,
        )

    await _coordinator(workflow_database).write_checkpoint(
        current,
        checkpoint_id=str(uuid4()),
        checkpoint_seq=1,
        phase="run",
        payload_json="{}",
        payload_hash="2" * 64,
        schema_version=1,
    )

    async with workflow_database.connect() as conn:
        count = await conn.scalar(
            select(text("COUNT(*)")).select_from(execution_checkpoints).where(
                execution_checkpoints.c.tenant_id == run_context.tenant_id,
                execution_checkpoints.c.workspace_id == run_context.workspace_id,
                execution_checkpoints.c.session_id == run_context.session_id,
                execution_checkpoints.c.run_id == run_context.run_id,
            )
        )
    assert count == 1


@pytest.mark.asyncio
async def test_checkpoint_returns_inserted_seq_inside_bound_transaction(workflow_database: Database):
    run_context = await _create_run_context(workflow_database, suffix="-seq-bound")

    async with workflow_database.write_transaction() as conn:
        coordinator = WorkflowCoordinator(
            workflow_database,
            settings=Settings(_config_file="/nonexistent"),
            connection=conn,
        )
        lease = await coordinator.start_run_with_checkpoint(run_context, "runtime")
        second = await coordinator.checkpoint(
            lease,
            CheckpointPhase.MODEL_OUTPUT_COMMITTED,
            {
                "run_id": run_context.run_id,
                "message_id": str(uuid4()),
                "output_digest": "f" * 64,
                "model_cursor": "cursor-bound-seq",
                "cursor": "cursor-bound-seq",
            },
        )
        latest = await coordinator._repository(conn).get_latest_checkpoint(run_context)

        assert latest is not None
        assert second.checkpoint_seq == 2
        assert latest.checkpoint_seq == 2
        assert second.checkpoint_seq == latest.checkpoint_seq

    checkpoints = await _checkpoint_rows(workflow_database, run_context)
    assert [row["checkpoint_seq"] for row in checkpoints] == [1, 2]


@pytest.mark.asyncio
async def test_start_run_with_checkpoint_rolls_back_when_checkpoint_insert_fails(
    workflow_database: Database,
    monkeypatch: pytest.MonkeyPatch,
):
    run_context = await _create_run_context(workflow_database, suffix="-start-rollback")
    coordinator = _coordinator(workflow_database)

    from multiclaw.storage.repositories.workflow import WorkflowRepository

    async def fail_insert(self, lease, **kwargs):
        del lease, kwargs
        raise RuntimeError("checkpoint insert failed")

    monkeypatch.setattr(WorkflowRepository, "_insert_checkpoint", fail_insert)

    with pytest.raises(RuntimeError, match="checkpoint insert failed"):
        await coordinator.start_run_with_checkpoint(run_context, "runtime")

    assert await coordinator.get_run(run_context) is None
    assert await _checkpoint_rows(workflow_database, run_context) == []


@pytest.mark.asyncio
async def test_finish_run_with_checkpoint_rolls_back_terminal_transition_when_checkpoint_insert_fails(
    workflow_database: Database,
    monkeypatch: pytest.MonkeyPatch,
):
    run_context = await _create_run_context(workflow_database, suffix="-finish-rollback")
    coordinator = _coordinator(workflow_database)
    lease = await coordinator.start_run_with_checkpoint(run_context, "runtime")

    from multiclaw.storage.repositories.workflow import WorkflowRepository

    original_insert = WorkflowRepository._insert_checkpoint

    async def fail_terminal_insert(self, lease, **kwargs):
        if kwargs.get("phase") == CheckpointPhase.RUN_TERMINAL.value:
            raise RuntimeError("terminal checkpoint insert failed")
        return await original_insert(self, lease, **kwargs)

    monkeypatch.setattr(WorkflowRepository, "_insert_checkpoint", fail_terminal_insert)

    with pytest.raises(RuntimeError, match="terminal checkpoint insert failed"):
        await coordinator.finish_run_with_checkpoint(lease, RunStatus.COMPLETED)

    record = await coordinator.get_run(run_context)
    assert record is not None
    assert record.status is RunStatus.RUNNING
    checkpoints = await _checkpoint_rows(workflow_database, run_context)
    assert [row["phase"] for row in checkpoints] == [CheckpointPhase.RUN_STARTED.value]


@pytest.mark.asyncio
async def test_execution_dispatching_checkpoint_rejects_invalid_phase_status(workflow_database: Database):
    run_context = await _create_run_context(workflow_database, suffix="-dispatch-invalid-status")
    coordinator = _coordinator(workflow_database)
    lease = await coordinator.start_run(run_context, "runtime")
    execution_id = await _seed_execution(workflow_database, lease, status=ExecutionStatus.NOT_STARTED)

    with pytest.raises(InvalidTransitionError):
        await coordinator.checkpoint(
            lease,
            CheckpointPhase.EXECUTION_DISPATCHING,
            {
                "run_id": run_context.run_id,
                "execution_id": execution_id,
                "tool_call_id": f"call-{execution_id}",
                "recovery_strategy": "idempotent_retry",
                "input_hash": "1" * 64,
                "input_ref": f"tool_execution:{execution_id}:input_payload_json",
                "idempotency_key": "idem-1",
                "dispatch_cursor": "cursor-dispatch-invalid",
                "cursor": "cursor-dispatch-invalid",
            },
            execution_id=execution_id,
            execution_expected_status=ExecutionStatus.NOT_STARTED,
            execution_expected_version=1,
        )


@pytest.mark.asyncio
async def test_execution_dispatching_checkpoint_accepts_allowed_status_and_detects_version_conflict(
    workflow_database: Database,
):
    run_context = await _create_run_context(workflow_database, suffix="-dispatch-valid")
    coordinator = _coordinator(workflow_database)
    lease = await coordinator.start_run(run_context, "runtime")
    execution_id = await _seed_execution(workflow_database, lease, status=ExecutionStatus.EXECUTING)

    await coordinator.checkpoint(
        lease,
        CheckpointPhase.EXECUTION_DISPATCHING,
        {
            "run_id": run_context.run_id,
            "execution_id": execution_id,
            "tool_call_id": f"call-{execution_id}",
            "recovery_strategy": "idempotent_retry",
            "input_hash": "1" * 64,
            "input_ref": f"tool_execution:{execution_id}:input_payload_json",
            "idempotency_key": "idem-1",
            "dispatch_cursor": "cursor-dispatch-valid",
            "cursor": "cursor-dispatch-valid",
        },
        execution_id=execution_id,
        execution_expected_status=ExecutionStatus.EXECUTING,
        execution_expected_version=1,
    )

    with pytest.raises(VersionConflictError):
        await coordinator.checkpoint(
            lease,
            CheckpointPhase.EXECUTION_DISPATCHING,
            {
                "run_id": run_context.run_id,
                "execution_id": execution_id,
                "tool_call_id": f"call-{execution_id}",
                "recovery_strategy": "idempotent_retry",
                "input_hash": "1" * 64,
                "input_ref": f"tool_execution:{execution_id}:input_payload_json",
                "idempotency_key": "idem-1",
                "dispatch_cursor": "cursor-dispatch-version",
                "cursor": "cursor-dispatch-version",
            },
            execution_id=execution_id,
            execution_expected_status=ExecutionStatus.EXECUTING,
            execution_expected_version=2,
        )


@pytest.mark.asyncio
async def test_execution_result_observed_checkpoint_rejects_invalid_phase_status(workflow_database: Database):
    run_context = await _create_run_context(workflow_database, suffix="-result-invalid-status")
    coordinator = _coordinator(workflow_database)
    lease = await coordinator.start_run(run_context, "runtime")
    execution_id = await _seed_execution(workflow_database, lease, status=ExecutionStatus.EXECUTING)

    with pytest.raises(InvalidTransitionError):
        await coordinator.checkpoint(
            lease,
            CheckpointPhase.EXECUTION_RESULT_OBSERVED,
            {
                "run_id": run_context.run_id,
                "execution_id": execution_id,
                "result_status": ExecutionStatus.EXECUTING.value,
                "result_digest": "2" * 64,
                "result_ref": "workspace://results/current.json",
                "resume_cursor": "cursor-result-invalid",
                "cursor": "cursor-result-invalid",
            },
            execution_id=execution_id,
            execution_expected_status=ExecutionStatus.EXECUTING,
            execution_expected_version=1,
        )


@pytest.mark.asyncio
async def test_execution_result_observed_checkpoint_accepts_terminal_status_and_respects_stale_fence(
    workflow_database: Database,
):
    run_context = await _create_run_context(workflow_database, suffix="-result-valid")
    coordinator = _coordinator(workflow_database)
    first = await coordinator.start_run(run_context, "runtime-1")
    execution_id = await _seed_execution(workflow_database, first, status=ExecutionStatus.SUCCEEDED)

    await _expire_lease_with_db_clock(workflow_database, run_context)
    current = await coordinator.acquire_run(run_context, "runtime-2")

    with pytest.raises(StaleFenceError):
        await coordinator.checkpoint(
            first,
            CheckpointPhase.EXECUTION_RESULT_OBSERVED,
            {
                "run_id": run_context.run_id,
                "execution_id": execution_id,
                "result_status": ExecutionStatus.SUCCEEDED.value,
                "result_digest": "3" * 64,
                "result_ref": "workspace://results/final.json",
                "resume_cursor": "cursor-result-stale",
                "cursor": "cursor-result-stale",
            },
            execution_id=execution_id,
            execution_expected_status=ExecutionStatus.SUCCEEDED,
            execution_expected_version=1,
        )

    await coordinator.checkpoint(
        current,
        CheckpointPhase.EXECUTION_RESULT_OBSERVED,
        {
            "run_id": run_context.run_id,
            "execution_id": execution_id,
            "result_status": ExecutionStatus.SUCCEEDED.value,
            "result_digest": "3" * 64,
            "result_ref": "workspace://results/final.json",
            "resume_cursor": "cursor-result-valid",
            "cursor": "cursor-result-valid",
        },
        execution_id=execution_id,
        execution_expected_status=ExecutionStatus.SUCCEEDED,
        execution_expected_version=1,
    )


@pytest.mark.asyncio
async def test_start_run_enforces_persisted_quota(workflow_database: Database):
    settings = Settings(_config_file="/nonexistent", runtime={"max_concurrent_runs_per_tenant": 2})
    tenant_id, workspace_id = await _seed_user(workflow_database, "quota@example.com")
    base = TenantContext(tenant_id=tenant_id, workspace_id=workspace_id)
    contexts: list[TenantContext] = []
    async with TenantUnitOfWork(workflow_database, base) as uow:
        for index in range(3):
            session = await uow.sessions.create(title=f"Quota {index}")
            contexts.append(base.for_run(session.id, str(uuid4())))

    results = await asyncio.gather(
        _coordinator(workflow_database, settings).start_run(contexts[0], "runtime-a"),
        _coordinator(workflow_database, settings).start_run(contexts[1], "runtime-b"),
        _coordinator(workflow_database, settings).start_run(contexts[2], "runtime-c"),
        return_exceptions=True,
    )

    assert sum(isinstance(result, RunLease) for result in results) == 2
    assert sum(isinstance(result, TenantRunQuotaError) for result in results) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("shift_hours", (-24, 24))
async def test_lease_takeover_uses_db_clock_not_python_wall_time(
    workflow_database: Database,
    monkeypatch: pytest.MonkeyPatch,
    shift_hours: int,
):
    run_context = await _create_run_context(workflow_database, suffix=f"-clock-{shift_hours}")
    shifted = time.time() + (shift_hours * 3600)
    monkeypatch.setattr(time, "time", lambda: shifted)

    first = await _coordinator(workflow_database).start_run(run_context, "runtime-1")
    await _expire_lease_with_db_clock(workflow_database, run_context)
    second = await _coordinator(workflow_database).acquire_run(run_context, "runtime-2")

    assert second.fencing_token == first.fencing_token + 1


@pytest.mark.asyncio
async def test_tenant_context_rejects_active_user_without_default_workspace():
    request = Request({"type": "http", "headers": []})
    user = UserRecord(
        id=str(uuid4()),
        email="orphan@example.com",
        status="active",
        default_workspace_id=None,
        auth_epoch=0,
        created_at=1,
        updated_at=1,
    )

    with pytest.raises(HTTPException, match="Account unavailable") as exc_info:
        await tenant_context(request, user)

    assert exc_info.value.status_code == 403


def test_plan_checkpoint_payloads_are_strict_and_cursor_bound():
    awaiting = PlanAwaitingApprovalPayload(
        run_id=str(uuid4()),
        plan_id=str(uuid4()),
        plan_version=1,
        plan_digest="a" * 64,
        decision_cursor="decision-1",
        cursor="decision-1",
    )
    ready = PlanStepReadyPayload(
        run_id=str(uuid4()),
        plan_id=str(uuid4()),
        plan_version=1,
        plan_digest="a" * 64,
        step_id=str(uuid4()),
        step_run_id=str(uuid4()),
        attempt=1,
        execution_cursor="dispatch_step",
        cursor="dispatch_step",
    )
    replan = PlanReplanRequiredPayload(
        run_id=str(uuid4()),
        plan_id=str(uuid4()),
        plan_version=1,
        plan_digest="a" * 64,
        failed_step_run_id=str(uuid4()),
        failure_digest="b" * 64,
        revision_cursor="generate_revision",
        cursor="generate_revision",
    )

    assert awaiting.next_step == "plan_decision"
    assert ready.next_step == "plan_step_execution"
    assert replan.next_step == "plan_revision"
    assert (
        PHASE_PAYLOADS[CheckpointPhase.PLAN_AWAITING_APPROVAL]
        is PlanAwaitingApprovalPayload
    )
    assert PHASE_PAYLOADS[CheckpointPhase.PLAN_STEP_READY] is PlanStepReadyPayload
    assert (
        PHASE_PAYLOADS[CheckpointPhase.PLAN_REPLAN_REQUIRED]
        is PlanReplanRequiredPayload
    )

    for payload in (awaiting, ready, replan):
        with pytest.raises(ValidationError):
            type(payload).model_validate(
                {**payload.model_dump(), "cursor": "different"}
            )
        with pytest.raises(ValidationError):
            type(payload).model_validate(
                {**payload.model_dump(), "unexpected": "field"}
            )

    with pytest.raises(ValidationError):
        PlanAwaitingApprovalPayload.model_validate(
            {**awaiting.model_dump(), "plan_version": True}
        )
    with pytest.raises(ValidationError):
        PlanAwaitingApprovalPayload.model_validate(
            {**awaiting.model_dump(), "plan_digest": "short"}
        )
    with pytest.raises(ValidationError):
        PlanAwaitingApprovalPayload.model_validate(
            {**awaiting.model_dump(), "plan_digest": "z" * 64}
        )
    with pytest.raises(ValidationError):
        PlanAwaitingApprovalPayload.model_validate(
            {**awaiting.model_dump(), "run_id": "x" * 36}
        )
    with pytest.raises(ValidationError):
        PlanAwaitingApprovalPayload.model_validate(
            {**awaiting.model_dump(), "plan_id": "x" * 36}
        )
    with pytest.raises(ValidationError):
        PlanStepReadyPayload.model_validate(
            {**ready.model_dump(), "attempt": True}
        )
    with pytest.raises(ValidationError):
        PlanStepReadyPayload.model_validate(
            {**ready.model_dump(), "attempt": 21}
        )
    with pytest.raises(ValidationError):
        PlanStepReadyPayload.model_validate(
            {**ready.model_dump(), "execution_cursor": "generate_revision"}
        )
    with pytest.raises(ValidationError):
        PlanReplanRequiredPayload.model_validate(
            {**replan.model_dump(), "revision_cursor": "select_next"}
        )


@pytest.mark.parametrize(
    ("phase", "payload"),
    (
        (
            CheckpointPhase.PLAN_AWAITING_APPROVAL,
            PlanAwaitingApprovalPayload(
                run_id="00000000-0000-0000-0000-000000000001",
                plan_id="00000000-0000-0000-0000-000000000002",
                plan_version=1,
                plan_digest="a" * 64,
                decision_cursor="plan-decision",
                cursor="plan-decision",
            ),
        ),
        (
            CheckpointPhase.PLAN_STEP_READY,
            PlanStepReadyPayload(
                run_id="00000000-0000-0000-0000-000000000001",
                plan_id="00000000-0000-0000-0000-000000000002",
                plan_version=1,
                plan_digest="a" * 64,
                step_id="00000000-0000-0000-0000-000000000003",
                step_run_id="00000000-0000-0000-0000-000000000004",
                attempt=1,
                execution_cursor="dispatch_step",
                cursor="dispatch_step",
            ),
        ),
        (
            CheckpointPhase.PLAN_REPLAN_REQUIRED,
            PlanReplanRequiredPayload(
                run_id="00000000-0000-0000-0000-000000000001",
                plan_id="00000000-0000-0000-0000-000000000002",
                plan_version=1,
                plan_digest="a" * 64,
                failed_step_run_id="00000000-0000-0000-0000-000000000004",
                failure_digest="b" * 64,
                revision_cursor="generate_revision",
                cursor="generate_revision",
            ),
        ),
    ),
)
def test_validate_phase_payload_revalidates_mutated_plan_instances(
    phase: CheckpointPhase,
    payload: PlanAwaitingApprovalPayload
    | PlanStepReadyPayload
    | PlanReplanRequiredPayload,
):
    payload.cursor = "tampered-cursor"

    with pytest.raises(CorruptCheckpointError):
        validate_phase_payload(phase, payload)


def test_validate_phase_payload_rebuilds_valid_legacy_typed_payload():
    payload = RunStartedPayload(
        tenant_id="00000000-0000-0000-0000-000000000001",
        workspace_id="00000000-0000-0000-0000-000000000002",
        session_id="00000000-0000-0000-0000-000000000003",
        run_id="00000000-0000-0000-0000-000000000004",
        started_at_ms=1,
        model_cursor="model-inference",
        cursor="model-inference",
    )

    phase, rebuilt = validate_phase_payload(CheckpointPhase.RUN_STARTED, payload)

    assert phase is CheckpointPhase.RUN_STARTED
    assert rebuilt == payload
    assert rebuilt is not payload


def test_waiting_run_can_resume_or_cancel_but_not_complete_directly():
    assert LEGAL_RUN_TRANSITIONS[RunStatus.AWAITING_USER] == frozenset(
        {RunStatus.RESUMING, RunStatus.CANCELLED}
    )


@pytest.mark.asyncio
async def test_start_plan_run_binds_versions_and_approval_checkpoint(
    workflow_database: Database,
):
    context = await _create_run_context(workflow_database, suffix="-plan-start")
    plan_id, plan_digest = await _create_plan_for_run(workflow_database, context)
    coordinator = _coordinator(workflow_database)

    lease = await coordinator.start_plan_run_with_checkpoint(
        context,
        "runtime-plan",
        plan_id=plan_id,
        plan_version=1,
        plan_digest=plan_digest,
    )
    run = await coordinator.get_run(context)
    rows = await _checkpoint_rows(workflow_database, context)

    assert run is not None
    assert run.status is RunStatus.AWAITING_USER
    assert (
        run.plan_id,
        run.initial_plan_version,
        run.active_plan_version,
        run.cancel_requested_at,
    ) == (plan_id, 1, 1, None)
    assert lease.version == run.version
    assert rows == [
        {
            "phase": CheckpointPhase.PLAN_AWAITING_APPROVAL.value,
            "checkpoint_seq": 1,
            "payload": {
                "schema_version": 1,
                "run_id": context.run_id,
                "plan_id": plan_id,
                "plan_version": 1,
                "plan_digest": plan_digest,
                "decision_cursor": f"plan:{plan_id}:v1:decision",
                "next_step": "plan_decision",
                "cursor": f"plan:{plan_id}:v1:decision",
            },
        }
    ]


@pytest.mark.parametrize("mismatch", ("version", "digest"))
@pytest.mark.asyncio
async def test_plan_run_start_rejects_unknown_version_or_digest_without_rows(
    workflow_database: Database,
    mismatch: str,
):
    context = await _create_run_context(workflow_database, suffix=f"-plan-{mismatch}")
    plan_id, plan_digest = await _create_plan_for_run(workflow_database, context)
    plan_version = 2 if mismatch == "version" else 1
    supplied_digest = (
        ("0" * 64 if plan_digest != "0" * 64 else "1" * 64)
        if mismatch == "digest"
        else plan_digest
    )
    coordinator = _coordinator(workflow_database)

    with pytest.raises(StaleFenceError, match="Plan version"):
        await coordinator.start_plan_run_with_checkpoint(
            context,
            "runtime-plan",
            plan_id=plan_id,
            plan_version=plan_version,
            plan_digest=supplied_digest,
        )

    assert await coordinator.get_run(context) is None
    assert await _checkpoint_rows(workflow_database, context) == []


@pytest.mark.asyncio
async def test_direct_run_hydration_keeps_plan_binding_empty(
    workflow_database: Database,
):
    context = await _create_run_context(workflow_database, suffix="-direct-binding")
    coordinator = _coordinator(workflow_database)

    await coordinator.start_run(context, "runtime-direct")
    run = await coordinator.get_run(context)

    assert run is not None
    assert (
        run.plan_id,
        run.initial_plan_version,
        run.active_plan_version,
        run.cancel_requested_at,
    ) == (None, None, None, None)


@pytest.mark.asyncio
async def test_approve_plan_resumes_with_new_fence_and_active_version(
    workflow_database: Database,
):
    context = await _create_run_context(workflow_database, suffix="-plan-resume")
    plan_id, plan_digest = await _create_plan_for_run(workflow_database, context)
    coordinator = _coordinator(workflow_database)
    await coordinator.start_plan_run_with_checkpoint(
        context,
        "runtime-plan",
        plan_id=plan_id,
        plan_version=1,
        plan_digest=plan_digest,
    )
    before = await coordinator.get_run(context)
    assert before is not None
    await _append_plan_version(workflow_database, context, plan_id)

    lease = await coordinator.resume_waiting_plan_run(
        context,
        runtime_instance_id="runtime-resume",
        plan_id=plan_id,
        plan_version=2,
        expected_run_version=before.version,
    )
    after = await coordinator.get_run(context)

    assert after is not None
    assert after.status is RunStatus.RESUMING
    assert after.active_plan_version == 2
    assert lease.fencing_token == before.fencing_token + 1
    assert lease.version == before.version + 1


@pytest.mark.asyncio
async def test_plan_step_checkpoint_rejects_stale_fence_without_writing(
    workflow_database: Database,
):
    context = await _create_run_context(workflow_database, suffix="-plan-stale-step")
    plan_id, plan_digest = await _create_plan_for_run(workflow_database, context)
    coordinator = _coordinator(workflow_database)
    stale = await coordinator.start_plan_run_with_checkpoint(
        context,
        "runtime-plan",
        plan_id=plan_id,
        plan_version=1,
        plan_digest=plan_digest,
    )
    checkpoints_before = await _checkpoint_rows(workflow_database, context)
    current = await coordinator.heartbeat(stale)

    with pytest.raises(StaleFenceError):
        await coordinator.checkpoint(
            stale,
            CheckpointPhase.PLAN_STEP_READY,
            PlanStepReadyPayload(
                run_id=str(context.run_id),
                plan_id=plan_id,
                plan_version=1,
                plan_digest=plan_digest,
                step_id=str(uuid4()),
                step_run_id=str(uuid4()),
                attempt=1,
                execution_cursor="dispatch_step",
                cursor="dispatch_step",
            ),
        )

    assert current.version > stale.version
    assert await _checkpoint_rows(workflow_database, context) == checkpoints_before


@pytest.mark.parametrize(
    "invalid_fields",
    (
        {"attempt": True},
        {"plan_digest": "not-a-sha256-digest"},
        {"next_step": "model_inference"},
        {"cursor": "continue_step"},
    ),
    ids=("boolean-attempt", "bad-digest", "wrong-next-step", "cursor-mismatch"),
)
@pytest.mark.asyncio
async def test_constructed_invalid_plan_step_checkpoint_is_rejected_without_writing(
    workflow_database: Database,
    invalid_fields: dict[str, object],
):
    context, coordinator, lease, plan_id, plan_digest = await _start_plan_checkpoint_run(
        workflow_database,
        suffix="-constructed-invalid-plan-step",
    )
    data = _plan_step_ready_data(context, plan_id, plan_digest)
    data.update(invalid_fields)
    payload = PlanStepReadyPayload.model_construct(**data)
    checkpoints_before = await _checkpoint_rows(workflow_database, context)

    with pytest.raises(CorruptCheckpointError):
        await coordinator.checkpoint(
            lease,
            CheckpointPhase.PLAN_STEP_READY,
            payload,
        )

    assert await _checkpoint_rows(workflow_database, context) == checkpoints_before


@pytest.mark.asyncio
async def test_mutated_plan_step_checkpoint_is_rejected_without_writing(
    workflow_database: Database,
):
    context, coordinator, lease, plan_id, plan_digest = await _start_plan_checkpoint_run(
        workflow_database,
        suffix="-mutated-plan-step",
    )
    payload = PlanStepReadyPayload.model_validate(
        _plan_step_ready_data(context, plan_id, plan_digest)
    )
    payload.cursor = "continue_step"
    checkpoints_before = await _checkpoint_rows(workflow_database, context)

    with pytest.raises(CorruptCheckpointError):
        await coordinator.checkpoint(
            lease,
            CheckpointPhase.PLAN_STEP_READY,
            payload,
        )

    assert await _checkpoint_rows(workflow_database, context) == checkpoints_before


@pytest.mark.asyncio
async def test_valid_typed_plan_step_checkpoint_is_persisted(
    workflow_database: Database,
):
    context, coordinator, lease, plan_id, plan_digest = await _start_plan_checkpoint_run(
        workflow_database,
        suffix="-valid-plan-step",
    )
    payload = PlanStepReadyPayload.model_validate(
        _plan_step_ready_data(context, plan_id, plan_digest)
    )
    checkpoints_before = await _checkpoint_rows(workflow_database, context)

    checkpoint = await coordinator.checkpoint(
        lease,
        CheckpointPhase.PLAN_STEP_READY,
        payload,
    )
    checkpoints_after = await _checkpoint_rows(workflow_database, context)

    assert checkpoint.phase is CheckpointPhase.PLAN_STEP_READY
    assert len(checkpoints_after) == len(checkpoints_before) + 1
    assert checkpoints_after[-1]["phase"] == CheckpointPhase.PLAN_STEP_READY.value
    assert checkpoints_after[-1]["payload"] == payload.model_dump(mode="json")


@pytest.mark.asyncio
async def test_revision_fences_waiting_run_without_activating_new_version(
    workflow_database: Database,
):
    context = await _create_run_context(workflow_database, suffix="-plan-revision")
    plan_id, plan_digest = await _create_plan_for_run(workflow_database, context)
    coordinator = _coordinator(workflow_database)
    await coordinator.start_plan_run_with_checkpoint(
        context,
        "runtime-plan",
        plan_id=plan_id,
        plan_version=1,
        plan_digest=plan_digest,
    )
    before = await coordinator.get_run(context)
    assert before is not None
    revised_digest = await _append_plan_version(workflow_database, context, plan_id)

    lease = await coordinator.fence_waiting_plan_run(
        context,
        runtime_instance_id="runtime-revision",
        plan_id=plan_id,
        plan_version=2,
        expected_run_version=before.version,
        plan_digest=revised_digest,
    )
    after = await coordinator.get_run(context)
    rows = await _checkpoint_rows(workflow_database, context)

    assert after is not None
    assert after.status is RunStatus.AWAITING_USER
    assert after.active_plan_version == 1
    assert lease.fencing_token == before.fencing_token + 1
    assert rows[-1]["phase"] == CheckpointPhase.PLAN_AWAITING_APPROVAL.value
    payload = rows[-1]["payload"]
    assert isinstance(payload, dict)
    assert payload["plan_version"] == 2


@pytest.mark.asyncio
async def test_cancel_waiting_plan_writes_terminal_checkpoint(
    workflow_database: Database,
):
    context = await _create_run_context(workflow_database, suffix="-plan-cancel")
    plan_id, plan_digest = await _create_plan_for_run(workflow_database, context)
    coordinator = _coordinator(workflow_database)
    await coordinator.start_plan_run_with_checkpoint(
        context,
        "runtime-plan",
        plan_id=plan_id,
        plan_version=1,
        plan_digest=plan_digest,
    )
    before = await coordinator.get_run(context)
    assert before is not None

    await coordinator.cancel_waiting_plan_run(
        context,
        runtime_instance_id="runtime-cancel",
        plan_id=plan_id,
        plan_version=1,
        expected_run_version=before.version,
    )
    after = await coordinator.get_run(context)
    rows = await _checkpoint_rows(workflow_database, context)

    assert after is not None
    assert after.status is RunStatus.CANCELLED
    assert after.finished_at is not None
    assert rows[-1]["phase"] == CheckpointPhase.RUN_TERMINAL.value
    payload = rows[-1]["payload"]
    assert isinstance(payload, dict)
    assert payload["terminal_status"] == RunStatus.CANCELLED.value


@pytest.mark.asyncio
async def test_request_cancellation_is_idempotent_and_immediately_finishes_waiting_plan(
    workflow_database: Database,
):
    context = await _create_run_context(workflow_database, suffix="-request-cancel")
    plan_id, plan_digest = await _create_plan_for_run(workflow_database, context)
    coordinator = _coordinator(workflow_database)
    await coordinator.start_plan_run_with_checkpoint(
        context,
        "runtime-plan",
        plan_id=plan_id,
        plan_version=1,
        plan_digest=plan_digest,
    )

    first = await coordinator.request_cancellation(context)
    second = await coordinator.request_cancellation(context)
    checkpoint = (await _checkpoint_rows(workflow_database, context))[-1]

    assert first.status is RunStatus.CANCELLED
    assert first.finished_at is not None
    assert second == first
    assert checkpoint["phase"] == CheckpointPhase.RUN_TERMINAL.value


@pytest.mark.asyncio
async def test_waiting_plan_cancellation_emits_one_post_commit_status_event(
    workflow_database: Database,
):
    context = await _create_run_context(workflow_database, suffix="-waiting-cancel-event")
    plan_id, plan_digest = await _create_plan_for_run(workflow_database, context)
    router = EventRouter()
    events = []

    async def capture(event):
        run = await _coordinator(workflow_database).get_run(context)
        rows = await _checkpoint_rows(workflow_database, context)
        assert run is not None and run.status is RunStatus.CANCELLED
        assert rows[-1]["phase"] == CheckpointPhase.RUN_TERMINAL.value
        events.append(event)

    router.subscribe(EventScope.from_context(context), capture)
    coordinator = WorkflowCoordinator(
        workflow_database,
        settings=Settings(_config_file="/nonexistent"),
        event_router=router,
    )
    await coordinator.start_plan_run_with_checkpoint(
        context,
        "runtime-plan",
        plan_id=plan_id,
        plan_version=1,
        plan_digest=plan_digest,
    )

    await coordinator.request_cancellation(context)
    await coordinator.request_cancellation(context)

    assert len(events) == 1
    assert events[0].event_type == "plan.run_status"
    assert events[0].data["status"] == "cancelled"
    assert events[0].data["plan_id"] == plan_id


@pytest.mark.asyncio
async def test_external_transaction_cancellation_defers_one_event_until_owner_commits(
    workflow_database: Database,
):
    context = await _create_run_context(workflow_database, suffix="-external-cancel-event")
    plan_id, plan_digest = await _create_plan_for_run(workflow_database, context)
    router = EventRouter()
    events = []

    async def capture(event):
        events.append(event)

    router.subscribe(EventScope.from_context(context), capture)
    post_commit_events = PostCommitEventQueue()

    async with workflow_database.write_transaction() as conn:
        coordinator = WorkflowCoordinator(
            workflow_database,
            settings=Settings(_config_file="/nonexistent"),
            connection=conn,
            event_router=router,
            post_commit_events=post_commit_events,
        )
        await coordinator.start_plan_run_with_checkpoint(
            context,
            "runtime-plan",
            plan_id=plan_id,
            plan_version=1,
            plan_digest=plan_digest,
        )
        with pytest.raises(ValueError, match="PostCommitEventQueue"):
            await WorkflowCoordinator(
                workflow_database,
                settings=Settings(_config_file="/nonexistent"),
                connection=conn,
                event_router=router,
            ).request_cancellation(context)
        await coordinator.request_cancellation(context)

        assert events == []
        assert post_commit_events.pending_count == 1
        with pytest.raises(RuntimeError, match="committed"):
            await post_commit_events.publish(router)

    await post_commit_events.publish(router)
    await post_commit_events.publish(router)

    assert len(events) == 1
    assert events[0].event_type == "plan.run_status"
    assert events[0].data["status"] == RunStatus.CANCELLED.value

    replay = _coordinator(workflow_database)
    await replay.request_cancellation(context)
    assert post_commit_events.pending_count == 0
    assert len(events) == 1


@pytest.mark.asyncio
async def test_external_transaction_cancellation_discards_deferred_event_after_rollback(
    workflow_database: Database,
):
    context = await _create_run_context(workflow_database, suffix="-external-cancel-rollback")
    plan_id, plan_digest = await _create_plan_for_run(workflow_database, context)
    await _coordinator(workflow_database).start_plan_run_with_checkpoint(
        context,
        "runtime-plan",
        plan_id=plan_id,
        plan_version=1,
        plan_digest=plan_digest,
    )
    router = EventRouter()
    events = []

    async def capture(event):
        events.append(event)

    router.subscribe(EventScope.from_context(context), capture)
    post_commit_events = PostCommitEventQueue()

    with pytest.raises(RuntimeError, match="force rollback"):
        async with workflow_database.write_transaction() as conn:
            coordinator = WorkflowCoordinator(
                workflow_database,
                settings=Settings(_config_file="/nonexistent"),
                connection=conn,
                event_router=router,
                post_commit_events=post_commit_events,
            )
            await coordinator.request_cancellation(context)
            assert post_commit_events.pending_count == 1
            assert events == []
            raise RuntimeError("force rollback")

    await post_commit_events.publish(router)

    run = await _coordinator(workflow_database).get_run(context)
    assert run is not None and run.status is RunStatus.AWAITING_USER
    assert post_commit_events.pending_count == 0
    assert events == []


@pytest.mark.asyncio
async def test_request_cancellation_persists_one_timestamp_for_running_plan(
    workflow_database: Database,
):
    context = await _create_run_context(workflow_database, suffix="-running-request-cancel")
    coordinator = _coordinator(workflow_database)
    await coordinator.start_run_with_checkpoint(context, "runtime-plan")
    before = await coordinator.get_run(context)
    assert before is not None

    first = await coordinator.request_cancellation(context)
    second = await coordinator.request_cancellation(context)

    assert first.status is RunStatus.RUNNING
    assert first.cancel_requested_at is not None
    assert first.version == before.version + 1
    assert second.cancel_requested_at == first.cancel_requested_at
    assert second.version == first.version


@pytest.mark.asyncio
async def test_concurrent_cancellation_requests_change_running_run_once(
    workflow_database: Database,
):
    context = await _create_run_context(workflow_database, suffix="-concurrent-cancel")
    coordinator = _coordinator(workflow_database)
    await coordinator.start_run_with_checkpoint(context, "runtime-plan")
    before = await coordinator.get_run(context)
    assert before is not None

    first, second = await asyncio.gather(
        coordinator.request_cancellation(context),
        coordinator.request_cancellation(context),
    )

    assert first.cancel_requested_at is not None
    assert second.cancel_requested_at == first.cancel_requested_at
    assert first.version == second.version == before.version + 1


@pytest.mark.asyncio
async def test_request_cancellation_keeps_terminal_run_unchanged(
    workflow_database: Database,
):
    context = await _create_run_context(workflow_database, suffix="-terminal-cancel")
    coordinator = _coordinator(workflow_database)
    lease = await coordinator.start_run_with_checkpoint(context, "runtime-plan")
    await coordinator.finish_run_with_checkpoint(lease, RunStatus.COMPLETED)
    before = await coordinator.get_run(context)
    assert before is not None

    after = await coordinator.request_cancellation(context)

    assert after == before


def test_run_hydration_rejects_partial_plan_binding():
    row = {
        "tenant_id": str(uuid4()),
        "workspace_id": str(uuid4()),
        "session_id": str(uuid4()),
        "run_id": str(uuid4()),
        "plan_id": str(uuid4()),
        "initial_plan_version": 1,
        "active_plan_version": None,
        "cancel_requested_at": None,
        "run_status": RunStatus.AWAITING_USER.value,
        "runtime_instance_id": "runtime",
        "lease_owner": "runtime",
        "fencing_token": 1,
        "lease_expires_at": 10_000,
        "heartbeat_at": 1,
        "version": 1,
        "created_at": 1,
        "updated_at": 1,
        "finished_at": None,
    }

    with pytest.raises(ValueError, match="incomplete Plan binding"):
        WorkflowRepository._run_from_row(row)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ("resume", "cancel", "fence"))
async def test_waiting_plan_mutations_reject_unknown_plan_version(
    workflow_database: Database,
    operation: str,
):
    context = await _create_run_context(
        workflow_database,
        suffix=f"-unknown-plan-version-{operation}",
    )
    plan_id, plan_digest = await _create_plan_for_run(workflow_database, context)
    coordinator = _coordinator(workflow_database)
    await coordinator.start_plan_run_with_checkpoint(
        context,
        "runtime-plan",
        plan_id=plan_id,
        plan_version=1,
        plan_digest=plan_digest,
    )
    before = await coordinator.get_run(context)
    assert before is not None
    checkpoints_before = await _checkpoint_rows(workflow_database, context)

    with pytest.raises(StaleFenceError):
        if operation == "resume":
            await coordinator.resume_waiting_plan_run(
                context,
                runtime_instance_id="runtime-stale",
                plan_id=plan_id,
                plan_version=2,
                expected_run_version=before.version,
            )
        elif operation == "cancel":
            await coordinator.cancel_waiting_plan_run(
                context,
                runtime_instance_id="runtime-stale",
                plan_id=plan_id,
                plan_version=2,
                expected_run_version=before.version,
            )
        else:
            await coordinator.fence_waiting_plan_run(
                context,
                runtime_instance_id="runtime-stale",
                plan_id=plan_id,
                plan_version=2,
                expected_run_version=before.version,
                plan_digest="b" * 64,
            )

    assert await coordinator.get_run(context) == before
    assert await _checkpoint_rows(workflow_database, context) == checkpoints_before
