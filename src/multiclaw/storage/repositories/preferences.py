from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from sqlalchemy import insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from multiclaw.security.redaction import redact
from multiclaw.storage.dialect import MySQLDialect, SQLiteDialect
from multiclaw.storage.schema import tenant_preferences
from multiclaw.tenancy.context import TenantContext

Dialect = SQLiteDialect | MySQLDialect

_UNSET = object()
_SLUG_RE = re.compile(r"[^a-z0-9_-]+")


@dataclass(frozen=True, slots=True)
class PromptTemplateRecord:
    id: str
    name: str
    title: str
    content: str
    description: str = ""


@dataclass(frozen=True, slots=True)
class TenantPreferencesRecord:
    tenant_id: str
    workspace_id: str
    default_model: str | None = None
    default_planning_mode: str | None = None
    fallback_models: tuple[str, ...] = field(default_factory=tuple)
    disabled_mcp_servers: tuple[str, ...] = field(default_factory=tuple)
    disabled_skills: tuple[str, ...] = field(default_factory=tuple)
    custom_instructions: str | None = None
    prompt_templates: tuple[PromptTemplateRecord, ...] = field(default_factory=tuple)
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


def _normalize_slug(raw: str) -> str:
    cleaned = _SLUG_RE.sub("-", raw.strip().lower().lstrip("/")).strip("-_")
    return cleaned[:48]


def _normalize_prompt_templates(
    items: Sequence[PromptTemplateRecord | dict[str, Any]],
) -> tuple[PromptTemplateRecord, ...]:
    seen_ids: set[str] = set()
    seen_names: set[str] = set()
    result: list[PromptTemplateRecord] = []
    for raw in items:
        if isinstance(raw, PromptTemplateRecord):
            tid = raw.id.strip() or str(uuid4())
            name = _normalize_slug(raw.name or raw.title)
            title = raw.title.strip()[:80]
            content = str(redact(raw.content.strip()))[:4000]
            description = raw.description.strip()[:200]
        elif isinstance(raw, dict):
            tid = str(raw.get("id") or "").strip() or str(uuid4())
            raw_title = str(raw.get("title") or "").strip()[:80]
            raw_name = str(raw.get("name") or raw_title).strip()
            name = _normalize_slug(raw_name)
            title = raw_title or name
            content = str(redact(str(raw.get("content") or "").strip()))[:4000]
            description = str(raw.get("description") or "").strip()[:200]
        else:
            continue
        if not name or not content:
            continue
        if tid in seen_ids or name in seen_names:
            continue
        seen_ids.add(tid)
        seen_names.add(name)
        result.append(
            PromptTemplateRecord(
                id=tid,
                name=name,
                title=title or name,
                content=content,
                description=description,
            )
        )
        if len(result) >= 30:
            break
    return tuple(result)


def _decode_prompt_templates(raw: object) -> tuple[PromptTemplateRecord, ...]:
    if not isinstance(raw, str) or not raw:
        return ()
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return ()
    if not isinstance(parsed, list):
        return ()
    return _normalize_prompt_templates(parsed)


def _encode_prompt_templates(items: Sequence[PromptTemplateRecord]) -> str:
    payload = [
        {
            "id": item.id,
            "name": item.name,
            "title": item.title,
            "content": item.content,
            "description": item.description,
        }
        for item in items
    ]
    return json.dumps(payload, ensure_ascii=False)


def _normalize_custom_instructions(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = str(redact(value.strip())).strip()
    if not cleaned:
        return None
    return cleaned[:4000]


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
                    tenant_preferences.c.custom_instructions,
                    tenant_preferences.c.prompt_templates_json,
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
            custom_instructions=(
                None
                if row["custom_instructions"] is None
                else _normalize_custom_instructions(str(row["custom_instructions"]))
            ),
            prompt_templates=_decode_prompt_templates(row["prompt_templates_json"]),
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
        custom_instructions: Any = _UNSET,
        prompt_templates: Any = _UNSET,
    ) -> TenantPreferencesRecord:
        existing = await self.get()
        eff_instructions = (
            existing.custom_instructions
            if custom_instructions is _UNSET
            else _normalize_custom_instructions(custom_instructions)
        )
        eff_templates = (
            existing.prompt_templates
            if prompt_templates is _UNSET
            else _normalize_prompt_templates(prompt_templates or ())
        )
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
            "custom_instructions": eff_instructions,
            "prompt_templates_json": _encode_prompt_templates(eff_templates),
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
