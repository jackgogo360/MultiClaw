from __future__ import annotations
import json
from dataclasses import dataclass
from uuid import uuid4

from pydantic import ValidationError

from sqlalchemy import and_, delete, exists, func, insert, or_, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from multiclaw.session.models import ChatSession, InvalidSessionTitleError, SessionStatus
from multiclaw.planner.models import PlanReference
from multiclaw.security.redaction import redact
from multiclaw.storage.dialect import MySQLDialect, SQLiteDialect
from multiclaw.storage.schema import (
    agent_plan_decisions,
    agent_plan_step_dependencies,
    agent_plan_step_runs,
    agent_plan_steps,
    agent_plan_versions,
    agent_plans,
    approval_requests,
    audit_logs,
    chat_sessions,
    execution_checkpoints,
    memory_entries,
    agent_runs,
    tool_executions,
    agent_jobs, agent_teams, agent_team_members, agent_team_tasks, agent_team_messages,
)
from multiclaw.tenancy.context import TenantContext


Dialect = SQLiteDialect | MySQLDialect


def _message_parts(metadata_json: object) -> list[dict[str, object]]:
    try:
        metadata = metadata_json if isinstance(metadata_json, dict) else json.loads(str(metadata_json))
    except (TypeError, ValueError, json.JSONDecodeError):
        return []
    parts = metadata.get("parts", []) if isinstance(metadata, dict) else []
    if not isinstance(parts, list):
        return []
    accepted: list[dict[str, object]] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        part_type = part.get("type")
        if part_type == "data-plan-created":
            try:
                reference = PlanReference.model_validate(part.get("data"))
            except ValidationError:
                continue
            accepted.append({"type": "data-plan-created", "data": reference.model_dump(mode="json")})
        elif part_type == "data-context-recall" and isinstance(part.get("data"), dict):
            raw_data = part["data"]
            accepted.append(
                {
                    "type": "data-context-recall",
                    "data": {
                        "pinned": list(raw_data.get("pinned", [])) if isinstance(raw_data.get("pinned"), list) else [],
                        "memories": list(raw_data.get("memories", [])) if isinstance(raw_data.get("memories"), list) else [],
                        "knowledge": list(raw_data.get("knowledge", [])) if isinstance(raw_data.get("knowledge"), list) else [],
                    },
                }
            )
    safe = redact({"parts": accepted})
    return safe.get("parts", []) if isinstance(safe, dict) else []


def _validate_title(title: str) -> str:
    try:
        return ChatSession(
            tenant_id="scope",
            workspace_id="scope",
            title=title,
        ).title
    except ValueError as exc:
        raise InvalidSessionTitleError(str(exc)) from exc


@dataclass(slots=True)
class SessionRepository:
    _conn: AsyncConnection
    _context: TenantContext
    _dialect: Dialect

    @property
    def connection(self) -> AsyncConnection:
        return self._conn

    async def create(self, title: str = "New Chat") -> ChatSession:
        session = ChatSession(
            tenant_id=self._context.tenant_id,
            workspace_id=self._context.workspace_id,
            title=_validate_title(title),
        )
        now_ms = self._dialect.db_now_ms()
        await self._conn.execute(
            insert(chat_sessions).values(
                id=session.id,
                tenant_id=session.tenant_id,
                workspace_id=session.workspace_id,
                title=session.title,
                status=SessionStatus.ACTIVE.value,
                created_at=now_ms,
                updated_at=now_ms,
                last_message_at=None,
                metadata_json=session.metadata_json(),
            )
        )
        created = await self.get(session.id)
        assert created is not None
        return created

    async def get(self, session_id: str) -> ChatSession | None:
        result = await self._conn.execute(
            select(
                chat_sessions.c.id,
                chat_sessions.c.tenant_id,
                chat_sessions.c.workspace_id,
                chat_sessions.c.title,
                chat_sessions.c.status,
                chat_sessions.c.created_at,
                chat_sessions.c.updated_at,
                chat_sessions.c.last_message_at,
                chat_sessions.c.metadata_json,
            )
            .where(
                chat_sessions.c.tenant_id == self._context.tenant_id,
                chat_sessions.c.workspace_id == self._context.workspace_id,
                chat_sessions.c.id == session_id,
            )
            .limit(1)
        )
        row = result.mappings().first()
        return None if row is None else ChatSession.from_row(row)

    async def list(self, include_archived: bool = False, query: str | None = None) -> list[ChatSession]:
        stmt = (
            select(
                chat_sessions.c.id,
                chat_sessions.c.tenant_id,
                chat_sessions.c.workspace_id,
                chat_sessions.c.title,
                chat_sessions.c.status,
                chat_sessions.c.created_at,
                chat_sessions.c.updated_at,
                chat_sessions.c.last_message_at,
                chat_sessions.c.metadata_json,
            )
            .where(
                chat_sessions.c.tenant_id == self._context.tenant_id,
                chat_sessions.c.workspace_id == self._context.workspace_id,
                ~exists(select(1).select_from(agent_jobs).where(
                    agent_jobs.c.tenant_id == chat_sessions.c.tenant_id,
                    agent_jobs.c.workspace_id == chat_sessions.c.workspace_id,
                    agent_jobs.c.child_session_id == chat_sessions.c.id,
                )),
            )
            .order_by(
                func.coalesce(chat_sessions.c.last_message_at, chat_sessions.c.created_at).desc(),
                chat_sessions.c.id.asc(),
            )
        )
        if not include_archived:
            stmt = stmt.where(chat_sessions.c.status == SessionStatus.ACTIVE.value)
        cleaned_query = (query or "").strip().lower()
        if cleaned_query:
            escaped = (
                cleaned_query.replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_")
            )
            like_pattern = f"%{escaped}%"
            stmt = stmt.where(
                or_(
                    func.lower(chat_sessions.c.title).like(like_pattern, escape="\\"),
                    exists(
                        select(1)
                        .select_from(memory_entries)
                        .where(
                            memory_entries.c.tenant_id == chat_sessions.c.tenant_id,
                            memory_entries.c.workspace_id == chat_sessions.c.workspace_id,
                            memory_entries.c.session_id == chat_sessions.c.id,
                            memory_entries.c.type == "chat_message",
                            func.lower(memory_entries.c.content).like(like_pattern, escape="\\"),
                        )
                    ),
                )
            )
        result = await self._conn.execute(stmt)
        return [ChatSession.from_row(row) for row in result.mappings().all()]

    async def rename(self, session_id: str, title: str) -> ChatSession | None:
        normalized = _validate_title(title)
        result = await self._conn.execute(
            update(chat_sessions)
            .where(
                chat_sessions.c.tenant_id == self._context.tenant_id,
                chat_sessions.c.workspace_id == self._context.workspace_id,
                chat_sessions.c.id == session_id,
            )
            .values(title=normalized, updated_at=self._dialect.db_now_ms())
        )
        if result.rowcount == 0:
            return None
        return await self.get(session_id)

    async def archive(self, session_id: str) -> ChatSession | None:
        return await self._set_status(session_id, SessionStatus.ARCHIVED)

    async def restore(self, session_id: str) -> ChatSession | None:
        return await self._set_status(session_id, SessionStatus.ACTIVE)

    async def delete(self, session_id: str) -> None:
        child_sessions = (await self._conn.execute(select(agent_jobs.c.child_session_id).where(
            agent_jobs.c.tenant_id == self._context.tenant_id,
            agent_jobs.c.workspace_id == self._context.workspace_id,
            agent_jobs.c.session_id == session_id,
            agent_jobs.c.child_session_id.is_not(None),
        ))).scalars().all()
        for table in (agent_team_messages, agent_jobs, agent_team_tasks, agent_team_members, agent_teams):
            await self._conn.execute(delete(table).where(
                table.c.tenant_id == self._context.tenant_id,
                table.c.workspace_id == self._context.workspace_id,
                table.c.session_id == session_id,
            ))
        for child_session in child_sessions:
            await self.delete(child_session)
        def scoped(table):
            return (
                table.c.tenant_id == self._context.tenant_id,
                table.c.workspace_id == self._context.workspace_id,
                table.c.session_id == session_id,
            )

        for table in (agent_plan_step_runs,):
            await self._conn.execute(delete(table).where(*scoped(table)))
        for table in (execution_checkpoints, audit_logs, tool_executions, approval_requests):
            await self._conn.execute(delete(table).where(*scoped(table)))
        await self._conn.execute(delete(agent_runs).where(*scoped(agent_runs)))
        for table in (agent_plan_decisions, agent_plan_step_dependencies, agent_plan_steps, agent_plan_versions):
            await self._conn.execute(delete(table).where(*scoped(table)))
        await self._conn.execute(delete(agent_plans).where(*scoped(agent_plans)))
        await self._conn.execute(
            delete(memory_entries).where(
                memory_entries.c.tenant_id == self._context.tenant_id,
                memory_entries.c.workspace_id == self._context.workspace_id,
                memory_entries.c.session_id == session_id,
            )
        )
        await self._conn.execute(
            delete(chat_sessions).where(
                chat_sessions.c.tenant_id == self._context.tenant_id,
                chat_sessions.c.workspace_id == self._context.workspace_id,
                chat_sessions.c.id == session_id,
            )
        )

    async def get_messages(self, session_id: str, limit: int = 50) -> list[dict[str, object]]:
        result = await self._conn.execute(
            select(
                memory_entries.c.id,
                memory_entries.c.role,
                memory_entries.c.content,
                memory_entries.c.created_at,
                memory_entries.c.turn_index,
                memory_entries.c.metadata_json,
            )
            .where(
                memory_entries.c.tenant_id == self._context.tenant_id,
                memory_entries.c.workspace_id == self._context.workspace_id,
                memory_entries.c.session_id == session_id,
                memory_entries.c.type == "chat_message",
                memory_entries.c.role.in_(("user", "assistant")),
            )
            .order_by(
                memory_entries.c.created_at.desc(),
                memory_entries.c.turn_index.desc(),
                memory_entries.c.id.desc(),
            )
            .limit(limit)
        )
        rows = list(result.mappings().all())
        rows.reverse()
        messages: list[dict[str, object]] = []
        for row in rows:
            payload = {
                "id": str(row["id"]),
                "role": str(row["role"]),
                "content": str(row["content"]),
                "created_at": int(row["created_at"]),
                "parts": _message_parts(row["metadata_json"]),
            }
            safe_payload = redact(payload)
            messages.append(
                safe_payload if isinstance(safe_payload, dict) else payload
            )
        return messages

    async def list_pending_approvals(self, session_id: str) -> list[dict[str, object]]:
        result = await self._conn.execute(
            select(
                approval_requests.c.approval_id,
                approval_requests.c.approval_status,
                approval_requests.c.version,
                approval_requests.c.expires_at,
                approval_requests.c.resolved_at,
                approval_requests.c.tool_call_id,
                tool_executions.c.tool_name,
                tool_executions.c.input_payload_json,
            )
            .select_from(
                approval_requests.join(
                    tool_executions,
                    and_(
                        tool_executions.c.tenant_id == approval_requests.c.tenant_id,
                        tool_executions.c.workspace_id == approval_requests.c.workspace_id,
                        tool_executions.c.session_id == approval_requests.c.session_id,
                        tool_executions.c.run_id == approval_requests.c.run_id,
                        tool_executions.c.approval_id == approval_requests.c.approval_id,
                        tool_executions.c.tool_call_id == approval_requests.c.tool_call_id,
                    ),
                )
            )
            .where(
                approval_requests.c.tenant_id == self._context.tenant_id,
                approval_requests.c.workspace_id == self._context.workspace_id,
                approval_requests.c.session_id == session_id,
                approval_requests.c.approval_status == "awaiting_user",
            )
            .order_by(
                approval_requests.c.requested_at.asc(),
                approval_requests.c.approval_id.asc(),
            )
        )
        return [dict(row) for row in result.mappings().all()]

    async def touch_message(self, session_id: str, content: str) -> ChatSession | None:
        current = await self.get(session_id)
        if current is None:
            return None
        next_title = current.title
        if current.title == "New Chat":
            next_title = content.strip()[:40] or "New Chat"
        now_ms = self._dialect.db_now_ms()
        result = await self._conn.execute(
            update(chat_sessions)
            .where(
                chat_sessions.c.tenant_id == self._context.tenant_id,
                chat_sessions.c.workspace_id == self._context.workspace_id,
                chat_sessions.c.id == session_id,
            )
            .values(
                title=next_title,
                updated_at=now_ms,
                last_message_at=now_ms,
            )
        )
        if result.rowcount == 0:
            return None
        return await self.get(session_id)

    async def branch(
        self,
        session_id: str,
        *,
        from_message_id: str | None = None,
        edited_content: str | None = None,
        mode: str = "branch",
        title: str | None = None,
    ) -> tuple[ChatSession, int, str | None]:
        source = await self.get(session_id)
        if source is None:
            raise ValueError("session not found")

        messages = await self.get_messages(session_id, limit=500)
        prefix = list(messages)
        pending_prompt: str | None = None

        if from_message_id:
            target_idx = next(
                (idx for idx, msg in enumerate(messages) if msg.get("id") == from_message_id),
                None,
            )
            if target_idx is None:
                raise LookupError("message not found")
            target_msg = messages[target_idx]
            if mode == "edit":
                prefix = messages[:target_idx]
                pending_prompt = (edited_content or str(target_msg.get("content") or "")).strip()
            elif mode == "regenerate":
                if target_msg.get("role") == "assistant":
                    prefix = messages[:target_idx]
                    if prefix and prefix[-1].get("role") == "user":
                        pending_prompt = str(prefix[-1].get("content") or "").strip()
                        prefix = prefix[:-1]
                else:
                    prefix = messages[:target_idx]
                    pending_prompt = str(target_msg.get("content") or "").strip()
            else:
                prefix = messages[: target_idx + 1]
        elif mode == "edit" and edited_content:
            pending_prompt = edited_content.strip()

        base_title = (title or f"{source.title} (Branch)").strip()[:120] or "Branched Chat"
        branched = await self.create(title=base_title)
        now_ms = self._dialect.db_now_ms()

        last_content: str | None = None
        for turn_index, msg in enumerate(prefix, start=1):
            content = str(msg.get("content") or "")
            role = str(msg.get("role") or "user")
            await self._conn.execute(
                insert(memory_entries).values(
                    id=str(uuid4()),
                    tenant_id=self._context.tenant_id,
                    workspace_id=self._context.workspace_id,
                    session_id=branched.id,
                    content=content,
                    type="chat_message",
                    role=role,
                    turn_index=turn_index,
                    created_at=now_ms + turn_index,
                    metadata_json="{}",
                )
            )
            last_content = content

        if last_content is not None:
            touched = await self.touch_message(branched.id, last_content)
            if touched is not None:
                branched = touched

        return branched, len(prefix), (pending_prompt or None)

    async def _set_status(self, session_id: str, status: SessionStatus) -> ChatSession | None:
        result = await self._conn.execute(
            update(chat_sessions)
            .where(
                chat_sessions.c.tenant_id == self._context.tenant_id,
                chat_sessions.c.workspace_id == self._context.workspace_id,
                chat_sessions.c.id == session_id,
            )
            .values(status=status.value, updated_at=self._dialect.db_now_ms())
        )
        if result.rowcount == 0:
            return None
        return await self.get(session_id)
