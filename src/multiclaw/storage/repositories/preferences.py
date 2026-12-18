from __future__ import annotations

import json
from dataclasses import dataclass, field

from sqlalchemy import insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from multiclaw.storage.dialect import MySQLDialect, SQLiteDialect
from multiclaw.storage.schema import tenant_preferences
from multiclaw.tenancy.context import TenantContext

Dialect = SQLiteDialect | MySQLDialect


@dataclass(frozen=True, slots=True)
class TenantPreferencesRecord:
    tenant_id: str
    workspace_id: str
    default_model: str | None = None
    default_planning_mode: str | None = None
    fallback_models: tuple[str, ...] = field(default_factory=tuple)
    disabled_mcp_servers: tuple[str, ...] = field(default_factory=tuple)
    disabled_skills: tuple[str, ...] = field(default_factory=tuple)
    updated_at: int = 0


def _decode_string_tuple(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, str) or not raw:
        return ()
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return ()
    if not isinstance(parsed, list):
        return ()
    seen: set[str] = set()
    ordered: list[str] = []
    for item in parsed:
        if isinstance(item, str):
            trimmed = item.strip()
            if trimmed and trimmed not in seen:
                seen.add(trimmed)
                ordered.append(trimmed)
    return tuple(ordered)


def _normalize_string_tuple(values: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in values:
        trimmed = item.strip()
        if trimmed and trimmed not in seen:
            seen.add(trimmed)
            ordered.append(trimmed)
    return tuple(ordered)


@dataclass(slots=True)
class TenantPreferencesRepository:
    _conn: AsyncConnection
    _context: TenantContext
    _dialect: Dialect

    async def get(self) -> TenantPreferencesRecord:
        row = (
            await self._conn.execute(
                select(
                    tenant_preferences.c.tenant_id,
                    tenant_preferences.c.workspace_id,
                    tenant_preferences.c.default_model,
                    tenant_preferences.c.default_planning_mode,
                    tenant_preferences.c.fallback_models_json,
                    tenant_preferences.c.disabled_mcp_servers_json,
                    tenant_preferences.c.disabled_skills_json,
                    tenant_preferences.c.updated_at,
                )
                .where(
                    tenant_preferences.c.tenant_id == self._context.tenant_id,
                    tenant_preferences.c.workspace_id == self._context.workspace_id,
                )
                .limit(1)
            )
        ).mappings().first()
        if row is None:
            return TenantPreferencesRecord(
                tenant_id=self._context.tenant_id,
                workspace_id=self._context.workspace_id,
            )
        return TenantPreferencesRecord(
            tenant_id=str(row["tenant_id"]),
            workspace_id=str(row["workspace_id"]),
            default_model=None if row["default_model"] is None else str(row["default_model"]),
            default_planning_mode=(
                None if row["default_planning_mode"] is None else str(row["default_planning_mode"])
            ),
            fallback_models=_decode_string_tuple(row["fallback_models_json"]),
            disabled_mcp_servers=_decode_string_tuple(row["disabled_mcp_servers_json"]),
            disabled_skills=_decode_string_tuple(row["disabled_skills_json"]),
            updated_at=int(row["updated_at"]),
        )

    async def upsert(
        self,
        *,
        default_model: str | None = None,
        default_planning_mode: str | None = None,
        fallback_models: tuple[str, ...] | list[str] = (),
        disabled_mcp_servers: tuple[str, ...] | list[str] = (),
        disabled_skills: tuple[str, ...] | list[str] = (),
    ) -> TenantPreferencesRecord:
        now_ms = self._dialect.db_now_ms()
        normalized_fallbacks = _normalize_string_tuple(fallback_models)
        normalized_mcp = _normalize_string_tuple(disabled_mcp_servers)
        normalized_skills = _normalize_string_tuple(disabled_skills)
        values = {
            "default_model": default_model.strip() if isinstance(default_model, str) and default_model.strip() else None,
            "default_planning_mode": (
                default_planning_mode.strip()
                if isinstance(default_planning_mode, str) and default_planning_mode.strip()
                else None
            ),
            "fallback_models_json": json.dumps(list(normalized_fallbacks), ensure_ascii=False),
            "disabled_mcp_servers_json": json.dumps(list(normalized_mcp), ensure_ascii=False),
            "disabled_skills_json": json.dumps(list(normalized_skills), ensure_ascii=False),
            "updated_at": now_ms,
        }
        update_stmt = (
            update(tenant_preferences)
            .where(
                tenant_preferences.c.tenant_id == self._context.tenant_id,
                tenant_preferences.c.workspace_id == self._context.workspace_id,
            )
            .values(**values)
        )
        result = await self._conn.execute(update_stmt)
        if int(result.rowcount or 0) == 0:
            savepoint = await self._conn.begin_nested()
            try:
                await self._conn.execute(
                    insert(tenant_preferences).values(
                        tenant_id=self._context.tenant_id,
                        workspace_id=self._context.workspace_id,
                        **values,
                    )
                )
                await savepoint.commit()
            except IntegrityError as primary:
                await savepoint.rollback()
                retry = await self._conn.execute(update_stmt)
                if int(retry.rowcount or 0) == 0:
                    raise primary
            except BaseException:
                await savepoint.rollback()
                raise
        return await self.get()
