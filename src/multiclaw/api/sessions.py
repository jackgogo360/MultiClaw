from __future__ import annotations

import json
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from multiclaw.api.dependencies import tenant_uow, tenant_context
from multiclaw.tenancy import TenantContext
from multiclaw.auth.middleware import require_recent_auth
from multiclaw.observability import increment_metric, record_trace_event
from multiclaw.security.redaction import redact
from multiclaw.storage.uow import TenantUnitOfWork


router = APIRouter(prefix="/api")


class SessionCreateRequest(BaseModel):
    title: str = "New Chat"


class SessionRenameRequest(BaseModel):
    title: str


class SessionBranchRequest(BaseModel):
    from_message_id: str | None = None
    edited_content: str | None = Field(default=None, max_length=100_000)
    mode: Literal["branch", "edit", "regenerate"] = "branch"
    title: str | None = Field(default=None, max_length=128)


class PendingApprovalResponse(BaseModel):
    approval_id: str
    status: str
    version: int
    expires_at: int
    resolved_at: int | None
    tool_call_id: str
    tool_name: str
    tool_input: dict[str, Any]


def _redacted_tool_input(payload_json: object) -> dict[str, Any]:
    try:
        decoded = json.loads(str(payload_json))
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    if not isinstance(decoded, dict):
        return {}
    redacted = redact(decoded)
    return redacted if isinstance(redacted, dict) else {}


@router.get("/sessions")
async def list_sessions(
    include_archived: bool = False,
    q: str | None = Query(default=None, max_length=200),
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    sessions = await uow.sessions.list(include_archived=include_archived, query=q)
    return [session.model_dump(mode="json") for session in sessions]


@router.post("/sessions")
async def create_session(
    req: SessionCreateRequest,
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    session = await uow.sessions.create(title=req.title)
    return session.model_dump(mode="json")


@router.patch("/sessions/{session_id}")
async def rename_session(
    session_id: str,
    req: SessionRenameRequest,
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    session = await uow.sessions.get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="session not found")
    renamed = await uow.sessions.rename(session_id, req.title)
    assert renamed is not None
    return renamed.model_dump(mode="json")


@router.post("/sessions/{session_id}/archive")
async def archive_session(
    session_id: str,
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    session = await uow.sessions.get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="session not found")
    archived = await uow.sessions.archive(session_id)
    assert archived is not None
    return archived.model_dump(mode="json")


@router.post("/sessions/{session_id}/restore")
async def restore_session(
    session_id: str,
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    session = await uow.sessions.get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="session not found")
    restored = await uow.sessions.restore(session_id)
    assert restored is not None
    return restored.model_dump(mode="json")


@router.delete("/sessions/{session_id}")
async def delete_session(
    session_id: str,
    request: Request,
    _recent_user=Depends(require_recent_auth),
    context: TenantContext = Depends(tenant_context),
):
    del _recent_user
    session_context = context.for_session(session_id)
    async with request.app.state.database.connect() as conn:
        from multiclaw.storage.repositories.sessions import SessionRepository
        sessions = SessionRepository(conn, context, request.app.state.database.dialect)
        if await sessions.get(session_id) is None:
            raise HTTPException(status_code=404, detail="session not found")
    manager = getattr(request.app.state, "background_runs", None)
    if manager is not None:
        await manager.cancel_session(session_context)
    collaboration = getattr(request.app.state, "collaboration", None)
    if collaboration is not None:
        await collaboration.cancel_session(session_context)
        await collaboration.discard_session_artifacts(session_context)
    async with TenantUnitOfWork(request.app.state.database, context,
            planning_settings=request.app.state.settings.planning,
            workflow_settings=request.app.state.settings.workflow) as uow:
        await uow.sessions.delete(session_id)
    if collaboration is not None:
        collaboration.release_deleted_session(session_context)
    computer_sessions = getattr(request.app.state, "computer_sessions", None)
    if computer_sessions is not None:
        await computer_sessions.stop_session(
            context.tenant_id,
            context.workspace_id,
            session_id,
            purge=True,
        )
    return {"ok": True}


@router.get("/sessions/{session_id}/messages")
async def get_session_messages(
    session_id: str,
    limit: int = 50,
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    session = await uow.sessions.get(session_id)
    if session is None:
        increment_metric(
            "multiclaw_scope_fk_rejections_total",
            labels={"backend": "unknown", "operation": "session_messages", "status": "error", "error_class": "scope_fk_rejection"},
        )
        record_trace_event("scope_fk_rejection", attributes={"operation": "session_messages"})
        raise HTTPException(status_code=404, detail="session not found")
    return await uow.sessions.get_messages(session_id, limit)


@router.get(
    "/sessions/{session_id}/pending-approvals",
    response_model=list[PendingApprovalResponse],
)
async def get_session_pending_approvals(
    session_id: str,
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    session = await uow.sessions.get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="session not found")
    rows = await uow.sessions.list_pending_approvals(session_id)
    return [
        PendingApprovalResponse(
            approval_id=str(row["approval_id"]),
            status=str(row["approval_status"]),
            version=int(row["version"]),
            expires_at=int(row["expires_at"]),
            resolved_at=(
                None if row["resolved_at"] is None else int(row["resolved_at"])
            ),
            tool_call_id=str(row["tool_call_id"]),
            tool_name=str(row["tool_name"]),
            tool_input=_redacted_tool_input(row["input_payload_json"]),
        )
        for row in rows
    ]


@router.get("/sessions/{session_id}/export")
async def export_session(
    session_id: str,
    format: Literal["markdown", "json"] = "markdown",
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    session = await uow.sessions.get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="session not found")
    messages = await uow.sessions.get_messages(session_id, limit=500)
    if format == "json":
        payload = {
            "session": session.model_dump(mode="json"),
            "messages": messages,
        }
        return Response(
            content=json.dumps(payload, indent=2, ensure_ascii=False),
            media_type="application/json; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="session-{session_id}.json"'
            },
        )

    lines = [
        f"# {session.title}",
        "",
        f"- Session ID: `{session.id}`",
        f"- Status: `{session.status.value}`",
        "",
    ]
    for msg in messages:
        role_label = "User" if msg.get("role") == "user" else "Assistant"
        lines.append(f"## {role_label}")
        lines.append("")
        lines.append(str(msg.get("content") or ""))
        lines.append("")
    markdown = "\n".join(lines)
    return Response(
        content=markdown,
        media_type="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="session-{session_id}.md"'
        },
    )


@router.post("/sessions/{session_id}/branch", status_code=201)
async def branch_session(
    session_id: str,
    req: SessionBranchRequest,
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    try:
        branched, copied_count, pending_prompt = await uow.sessions.branch(
            session_id,
            from_message_id=req.from_message_id,
            edited_content=req.edited_content,
            mode=req.mode,
            title=req.title,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="session not found") from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="message not found") from exc
    return {
        "session": branched.model_dump(mode="json"),
        "copied_count": copied_count,
        "pending_prompt": pending_prompt,
    }
