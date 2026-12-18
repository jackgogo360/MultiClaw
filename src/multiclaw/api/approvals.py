import json
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncConnection

from multiclaw.api.dependencies import tenant_context
from multiclaw.governance.permission import build_rule_pattern_from_tool_call
from multiclaw.observability import increment_metric, record_trace_event
from multiclaw.storage.repositories.workflow import WorkflowRepository
from multiclaw.storage.schema import tool_executions
from multiclaw.storage.uow import TenantUnitOfWork
from multiclaw.tenancy import TenantContext
from multiclaw.workflow.coordinator import WorkflowCoordinator
from multiclaw.workflow.models import ApprovalRecord, InvalidTransitionError, VersionConflictError

router = APIRouter(prefix="/api")


class ApprovalDecisionRequest(BaseModel):
    approval_id: str
    approved: bool
    version: int
    remember_scope: Literal["once", "session", "workspace"] = "once"


class ApprovalDecisionBody(BaseModel):
    approved: bool
    version: int
    remember_scope: Literal["once", "session", "workspace"] = "once"


class ApprovalResponse(BaseModel):
    approval_id: str
    status: str
    version: int
    expires_at: int
    resolved_at: int | None = None
    remembered_rule_id: str | None = None

    @classmethod
    def from_record(
        cls,
        record: ApprovalRecord,
        *,
        remembered_rule_id: str | None = None,
    ) -> "ApprovalResponse":
        return cls(
            approval_id=record.approval_id,
            status=record.status.value,
            version=record.version,
            expires_at=record.expires_at,
            resolved_at=record.resolved_at,
            remembered_rule_id=remembered_rule_id,
        )


@router.get("/approvals/{approval_id}", response_model=ApprovalResponse)
async def get_approval(
    approval_id: str,
    request: Request,
    context: TenantContext = Depends(tenant_context),
):
    record = await _lookup_scoped_approval(request, context, approval_id)
    if record is None:
        raise HTTPException(status_code=404, detail="approval not found")
    return ApprovalResponse.from_record(record)


@router.post("/approvals/{approval_id}/decision", response_model=ApprovalResponse)
async def decide_approval(
    approval_id: str,
    body: ApprovalDecisionBody,
    request: Request,
    context: TenantContext = Depends(tenant_context),
):
    record = await _lookup_scoped_approval(request, context, approval_id)
    if record is None:
        raise HTTPException(status_code=404, detail="approval not found")
    coordinator = WorkflowCoordinator(request.app.state.database, settings=request.app.state.settings)
    try:
        resolved = await coordinator.decide_approval(
            context=record.context,
            approval_id=approval_id,
            approved=body.approved,
            version=body.version,
        )
    except InvalidTransitionError as error:
        if str(error) == "approval expired":
            raise HTTPException(status_code=410, detail="approval expired") from error
        raise HTTPException(status_code=409, detail="approval already resolved") from error
    except VersionConflictError as error:
        message = str(error)
        if message == "approval record not found":
            raise HTTPException(status_code=404, detail="approval not found") from error
        raise HTTPException(status_code=409, detail=message) from error
    increment_metric(
        "multiclaw_approval_recovery_total",
        labels={
            "backend": getattr(request.app.state.database.dialect, "name", "unknown"),
            "operation": "approval_decision",
            "status": resolved.status.value,
            "error_class": "approval_recovery",
        },
    )
    record_trace_event(
        "approval_recovery",
        attributes={"approval_id": approval_id, "status": resolved.status.value},
    )
    remembered_rule_id: str | None = None
    if body.approved and body.remember_scope in {"session", "workspace"}:
        remembered_rule_id = await _persist_remembered_rule(
            request=request,
            record=record,
            approval_id=approval_id,
            remember_scope=body.remember_scope,
        )
    return ApprovalResponse.from_record(resolved, remembered_rule_id=remembered_rule_id)


@router.post("/approve", include_in_schema=False)
async def approve_alias(
    req: ApprovalDecisionRequest,
    request: Request,
    context: TenantContext = Depends(tenant_context),
):
    return await decide_approval(
        req.approval_id,
        ApprovalDecisionBody(
            approved=req.approved,
            version=req.version,
            remember_scope=req.remember_scope,
        ),
        request,
        context,
    )


async def _persist_remembered_rule(
    *,
    request: Request,
    record: ApprovalRecord,
    approval_id: str,
    remember_scope: Literal["session", "workspace"],
) -> str | None:
    workspace_root: Path | None = None
    runtime_factory = getattr(request.app.state, "runtime_factory", None)
    resolver = getattr(runtime_factory, "workspace_resolver", None)
    if resolver is not None:
        workspace_root = resolver.resolve(record.context, create=False)

    async with TenantUnitOfWork(request.app.state.database, record.context) as uow:
        row = (
            await uow.conn.execute(
                select(
                    tool_executions.c.tool_name,
                    tool_executions.c.input_payload_json,
                )
                .where(
                    tool_executions.c.tenant_id == record.context.tenant_id,
                    tool_executions.c.workspace_id == record.context.workspace_id,
                    or_(
                        tool_executions.c.approval_id == approval_id,
                        tool_executions.c.tool_call_id == record.tool_call_id,
                    ),
                )
                .limit(1)
            )
        ).mappings().first()
        if row is None:
            return None
        try:
            canonical_input = json.loads(str(row["input_payload_json"]))
        except (TypeError, ValueError):
            canonical_input = {}
        if not isinstance(canonical_input, dict):
            canonical_input = {}
        pattern = build_rule_pattern_from_tool_call(
            str(row["tool_name"]),
            canonical_input,
            workspace_root=workspace_root,
        )
        if pattern is None:
            return None
        created = await uow.permission_rules.create_rule(
            tool_name=str(row["tool_name"]),
            pattern=pattern,
            effect="allow",
            priority=100,
            session_id=record.context.session_id if remember_scope == "session" else None,
        )
        return created.rule_id


async def _lookup_scoped_approval(
    request: Request,
    context: TenantContext,
    approval_id: str,
) -> ApprovalRecord | None:
    async with request.app.state.database.connect() as conn:
        repository = _repository(request, conn)
        return await repository.get_workspace_approval(
            context.tenant_id,
            context.workspace_id,
            approval_id,
        )


def _repository(request: Request, conn: AsyncConnection) -> WorkflowRepository:
    return WorkflowRepository(
        conn,
        request.app.state.database.dialect,
        request.app.state.settings.workflow.heartbeat_ms,
        request.app.state.settings.workflow.lease_ttl_ms,
    )
