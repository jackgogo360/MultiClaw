from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from sqlalchemy import delete, insert, or_, select
from sqlalchemy.ext.asyncio import AsyncConnection

from multiclaw.storage.dialect import MySQLDialect, SQLiteDialect
from multiclaw.storage.schema import permission_rules
from multiclaw.tenancy.context import TenantContext

Dialect = SQLiteDialect | MySQLDialect


@dataclass(frozen=True, slots=True)
class PermissionRuleRecord:
    rule_id: str
    tenant_id: str
    workspace_id: str
    session_id: str | None
    tool_name: str
    pattern: dict[str, Any]
    effect: str
    priority: int
    created_at: int


def _decode_pattern(raw: object) -> dict[str, Any]:
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _to_record(row: Any) -> PermissionRuleRecord:
    return PermissionRuleRecord(
        rule_id=str(row["rule_id"]),
        tenant_id=str(row["tenant_id"]),
        workspace_id=str(row["workspace_id"]),
        session_id=None if row["session_id"] is None else str(row["session_id"]),
        tool_name=str(row["tool_name"]),
        pattern=_decode_pattern(row["pattern_json"]),
        effect=str(row["effect"]),
        priority=int(row["priority"]),
        created_at=int(row["created_at"]),
    )


@dataclass(slots=True)
class PermissionRuleRepository:
    _conn: AsyncConnection
    _context: TenantContext
    _dialect: Dialect

    async def create_rule(
        self,
        *,
        tool_name: str,
        pattern: dict[str, Any],
        effect: str = "allow",
        priority: int = 100,
        session_id: str | None = None,
    ) -> PermissionRuleRecord:
        clean_tool = tool_name.strip().casefold()[:128]
        if not clean_tool:
            raise ValueError("tool_name is required")
        if effect not in {"allow", "deny", "ask"}:
            raise ValueError("effect must be allow, deny, or ask")

        rule_id = str(uuid4())
        now_ms = self._dialect.db_now_ms()
        await self._conn.execute(
            insert(permission_rules).values(
                rule_id=rule_id,
                tenant_id=self._context.tenant_id,
                workspace_id=self._context.workspace_id,
                session_id=session_id,
                tool_name=clean_tool,
                pattern_json=json.dumps(pattern, ensure_ascii=False, sort_keys=True),
                effect=effect,
                priority=int(priority),
                created_at=now_ms,
            )
        )
        created = await self.get_rule(rule_id)
        assert created is not None
        return created

    async def get_rule(self, rule_id: str) -> PermissionRuleRecord | None:
        row = (
            await self._conn.execute(
                select(permission_rules).where(
                    permission_rules.c.tenant_id == self._context.tenant_id,
                    permission_rules.c.workspace_id == self._context.workspace_id,
                    permission_rules.c.rule_id == rule_id,
                )
            )
        ).mappings().first()
        return None if row is None else _to_record(row)

    async def list_rules(
        self,
        *,
        tool_name: str | None = None,
        session_id: str | None = None,
        include_workspace: bool = True,
    ) -> list[PermissionRuleRecord]:
        filters = [
            permission_rules.c.tenant_id == self._context.tenant_id,
            permission_rules.c.workspace_id == self._context.workspace_id,
        ]
        if tool_name is not None:
            filters.append(permission_rules.c.tool_name == tool_name.strip().casefold())
        if session_id is not None:
            if include_workspace:
                filters.append(
                    or_(
                        permission_rules.c.session_id.is_(None),
                        permission_rules.c.session_id == session_id,
                    )
                )
            else:
                filters.append(permission_rules.c.session_id == session_id)
        elif not include_workspace:
            filters.append(permission_rules.c.session_id.is_not(None))

        rows = (
            await self._conn.execute(
                select(permission_rules)
                .where(*filters)
                .order_by(permission_rules.c.priority.desc(), permission_rules.c.created_at.desc())
            )
        ).mappings().all()
        return [_to_record(row) for row in rows]

    async def delete_rule(self, rule_id: str) -> bool:
        result = await self._conn.execute(
            delete(permission_rules).where(
                permission_rules.c.tenant_id == self._context.tenant_id,
                permission_rules.c.workspace_id == self._context.workspace_id,
                permission_rules.c.rule_id == rule_id,
            )
        )
        return int(result.rowcount or 0) == 1
