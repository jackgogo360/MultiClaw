"""Authenticated endpoints for declarative permission rules."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from multiclaw.api.dependencies import tenant_uow
from multiclaw.storage.repositories.permissions import PermissionRuleRecord
from multiclaw.storage.uow import TenantUnitOfWork

router = APIRouter(prefix="/api")


class PermissionRuleCreateRequest(BaseModel):
    tool_name: str = Field(..., min_length=1, max_length=128)
    pattern: dict[str, Any] = Field(default_factory=dict)
    effect: Literal["allow", "deny", "ask"] = "allow"
    priority: int = Field(default=100, ge=-1000, le=10_000)
    session_id: str | None = Field(default=None, max_length=64)


def _rule_payload(record: PermissionRuleRecord) -> dict[str, Any]:
    return {
        "rule_id": record.rule_id,
        "session_id": record.session_id,
        "scope": "session" if record.session_id is not None else "workspace",
        "tool_name": record.tool_name,
        "pattern": dict(record.pattern),
        "effect": record.effect,
        "priority": record.priority,
        "created_at": record.created_at,
    }


@router.get("/permission-rules")
async def list_permission_rules(
    tool_name: str | None = Query(default=None, max_length=128),
    session_id: str | None = Query(default=None, max_length=64),
    include_workspace: bool = Query(default=True),
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    rules = await uow.permission_rules.list_rules(
        tool_name=tool_name,
        session_id=session_id,
        include_workspace=include_workspace,
    )
    return {"rules": [_rule_payload(rule) for rule in rules]}


@router.post("/permission-rules", status_code=201)
async def create_permission_rule(
    body: PermissionRuleCreateRequest,
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    try:
        created = await uow.permission_rules.create_rule(
            tool_name=body.tool_name,
            pattern=body.pattern,
            effect=body.effect,
            priority=body.priority,
            session_id=body.session_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _rule_payload(created)


@router.delete("/permission-rules/{rule_id}")
async def delete_permission_rule(
    rule_id: str,
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    deleted = await uow.permission_rules.delete_rule(rule_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Permission rule not found")
    return {"deleted": True, "rule_id": rule_id}
