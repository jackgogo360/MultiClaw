from __future__ import annotations

import json
import re
from dataclasses import dataclass

from sqlalchemy import delete, insert, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from multiclaw.memory.models import MemoryEntry
from multiclaw.storage.dialect import MySQLDialect, SQLiteDialect
from multiclaw.storage.repositories.knowledge import tokenize_text
from multiclaw.storage.schema import memory_entries
from multiclaw.tenancy.context import TenantContext


Dialect = SQLiteDialect | MySQLDialect


def _note_cleanup_error(primary: BaseException, phase: str, error: BaseException) -> None:
    primary.add_note(f"{phase} cleanup failed: {type(error).__name__}: {error}")


def _terms(value: str) -> set[str]:
    return set(tokenize_text(value))


def _score(content: str, terms: set[str]) -> int:
    if not terms:
        return 0
    return len(_terms(content) & terms)


def _is_superseded(entry: MemoryEntry) -> bool:
    return bool(entry.metadata.get("superseded_by"))


def _is_resolved(entry: MemoryEntry) -> bool:
    return entry.metadata.get("resolved") is True


def _memory_priority_tuple(entry: MemoryEntry) -> tuple[int, int]:
    pinned = 1 if entry.metadata.get("pinned") is True else 0
    raw_hits = entry.metadata.get("hit_count", 0)
    try:
        hit_count = max(0, int(raw_hits))
    except (TypeError, ValueError):
        hit_count = 0
    return pinned, hit_count


@dataclass(slots=True)
class MemoryRepository:
    _conn: AsyncConnection
    _context: TenantContext
    _dialect: Dialect

    @property
    def connection(self) -> AsyncConnection:
        return self._conn

    async def save(self, entry: MemoryEntry) -> MemoryEntry:
        row = self._prepare_entry(entry)
        now_ms = self._dialect.db_now_ms()
        values = {
            "id": row.id,
            "tenant_id": self._context.tenant_id,
            "workspace_id": self._context.workspace_id,
            "session_id": row.session_id,
            "content": row.content,
            "type": row.type,
            "role": row.role,
            "turn_index": row.turn_index,
            "created_at": now_ms,
            "metadata_json": row.metadata_json(),
        }
        update_result = await self._full_scope_update(row.id, row.session_id, values)
        if update_result.rowcount == 0:
            savepoint = await self._conn.begin_nested()
            try:
                await self._conn.execute(insert(memory_entries).values(**values))
                await savepoint.commit()
            except IntegrityError as primary:
                await self._rollback_savepoint(savepoint, primary)
                retry_result = await self._full_scope_update(row.id, row.session_id, values)
                if retry_result.rowcount == 0:
                    raise primary
            except BaseException as primary:
                await self._rollback_savepoint(savepoint, primary)
                raise primary
        saved = await self._get_row(row.id, row.session_id)
        assert saved is not None
        return saved

    async def query(
        self,
        query: str,
        top_k: int,
        entry_type: str | None = None,
    ) -> list[MemoryEntry]:
        rows = await self._load_rows(
            entry_type=entry_type,
            limit=None,
            visible_scope="session_or_long_term",
        )
        terms = _terms(query)
        ranked = [
            (row, _score(row.content, terms), index)
            for index, row in enumerate(rows)
            if (entry_type != "chat_message" or row.session_id == self._context.session_id)
            and not _is_superseded(row)
            and not _is_resolved(row)
        ]
        ranked.sort(
            key=lambda item: (
                item[1],
                *_memory_priority_tuple(item[0]),
                item[0].created_at,
                item[0].turn_index,
                -item[2],
            ),
            reverse=True,
        )
        return [row for row, score, _ in ranked if score > 0][:top_k]

    async def recent(
        self,
        limit: int,
        entry_type: str | None = None,
    ) -> list[MemoryEntry]:
        return await self._load_rows(
            entry_type=entry_type,
            limit=limit,
            visible_scope="session_only",
        )

    async def has_final_summary(self, run_id: str) -> bool:
        if self._context.session_id is None:
            return False
        like_escape = "^"
        escaped_run_id = (
            run_id.replace(like_escape, like_escape * 2)
            .replace("%", f"{like_escape}%")
            .replace("_", f"{like_escape}_")
        )
        result = await self._conn.execute(
            select(memory_entries.c.metadata_json).where(
                memory_entries.c.tenant_id == self._context.tenant_id,
                memory_entries.c.workspace_id == self._context.workspace_id,
                memory_entries.c.session_id == self._context.session_id,
                memory_entries.c.type == "chat_message",
                memory_entries.c.role == "assistant",
                memory_entries.c.metadata_json.like(
                    '%"kind":"plan_final_summary"%', escape=like_escape
                ),
                memory_entries.c.metadata_json.like(
                    f'%"run_id":"{escaped_run_id}"%', escape=like_escape
                ),
            )
        )
        for metadata_json in result.scalars():
            try:
                metadata = json.loads(str(metadata_json))
            except (TypeError, ValueError):
                continue
            if (
                isinstance(metadata, dict)
                and metadata.get("kind") == "plan_final_summary"
                and metadata.get("run_id") == run_id
            ):
                return True
        return False

    async def context(
        self,
        max_chars: int,
        limit: int,
        entry_type: str | None = None,
    ) -> list[MemoryEntry]:
        selected: list[MemoryEntry] = []
        used = 0
        for entry in await self.recent(limit=limit, entry_type=entry_type):
            entry_len = len(entry.content)
            separator = 1 if selected else 0
            if used + separator + entry_len > max_chars:
                continue
            selected.append(entry)
            used += separator + entry_len
        return list(reversed(selected))

    async def forget(self, entry_id: str) -> None:
        await self._conn.execute(
            delete(memory_entries).where(
                memory_entries.c.tenant_id == self._context.tenant_id,
                memory_entries.c.workspace_id == self._context.workspace_id,
                memory_entries.c.id == entry_id,
                self._visibility_filter(include_long_term=True),
            )
        )

    async def _load_rows(
        self,
        *,
        entry_type: str | None,
        limit: int | None,
        visible_scope: str,
    ) -> list[MemoryEntry]:
        filters = [
            memory_entries.c.tenant_id == self._context.tenant_id,
            memory_entries.c.workspace_id == self._context.workspace_id,
        ]
        if entry_type is not None:
            filters.append(memory_entries.c.type == entry_type)
        else:
            filters.append(memory_entries.c.type.not_in(("tool_result", "run_event", "run_journal", "run_usage", "tenant_usage", "run_queue")))
        if entry_type == "chat_message" and self._context.session_id is None:
            raise ValueError("session_id is required for chat_message queries")
        filters.append(self._visibility_filter(include_long_term=visible_scope == "session_or_long_term"))

        query = (
            select(
                memory_entries.c.id,
                memory_entries.c.content,
                memory_entries.c.type,
                memory_entries.c.session_id,
                memory_entries.c.role,
                memory_entries.c.turn_index,
                memory_entries.c.created_at,
                memory_entries.c.metadata_json,
            )
            .where(*filters)
            .order_by(
                memory_entries.c.created_at.desc(),
                memory_entries.c.turn_index.desc(),
                memory_entries.c.id.desc(),
            )
        )
        if limit is not None:
            query = query.limit(limit)
        result = await self._conn.execute(query)
        return [MemoryEntry.from_row(row) for row in result.mappings().all()]

    async def _get_row(
        self,
        entry_id: str,
        target_session_id: str | None,
        *,
        for_update: bool = False,
    ) -> MemoryEntry | None:
        statement = (
            select(
                memory_entries.c.id,
                memory_entries.c.content,
                memory_entries.c.type,
                memory_entries.c.session_id,
                memory_entries.c.role,
                memory_entries.c.turn_index,
                memory_entries.c.created_at,
                memory_entries.c.metadata_json,
            )
            .where(
                memory_entries.c.tenant_id == self._context.tenant_id,
                memory_entries.c.workspace_id == self._context.workspace_id,
                memory_entries.c.id == entry_id,
                self._exact_scope_filter(target_session_id),
            )
            .limit(1)
        )
        if for_update:
            statement = statement.with_for_update()
        result = await self._conn.execute(statement)
        row = result.mappings().first()
        return None if row is None else MemoryEntry.from_row(row)

    async def get(
        self,
        entry_id: str,
        target_session_id: str | None = None,
        *,
        for_update: bool = False,
    ) -> MemoryEntry | None:
        return await self._get_row(
            entry_id,
            target_session_id,
            for_update=for_update,
        )

    def _prepare_entry(self, entry: MemoryEntry) -> MemoryEntry:
        if entry.type == "chat_message":
            if self._context.session_id is None:
                raise ValueError("session_id is required for chat_message entries")
            session_id = self._context.session_id if entry.session_id is None else entry.session_id
            if session_id != self._context.session_id:
                raise ValueError("session_id must match the current context")
            return entry.model_copy(update={"session_id": session_id})
        if entry.session_id is None:
            return entry
        if self._context.session_id is None or entry.session_id != self._context.session_id:
            raise ValueError("session_id must match the current context")
        return entry

    async def _full_scope_update(
        self,
        entry_id: str,
        target_session_id: str | None,
        values: dict[str, object],
    ):
        return await self._conn.execute(
            update(memory_entries)
            .where(
                memory_entries.c.tenant_id == self._context.tenant_id,
                memory_entries.c.workspace_id == self._context.workspace_id,
                memory_entries.c.id == entry_id,
                self._exact_scope_filter(target_session_id),
            )
            .values(**values)
        )

    async def _rollback_savepoint(self, savepoint, primary: BaseException) -> None:
        if not savepoint.is_active:
            return
        try:
            await savepoint.rollback()
        except BaseException as error:
            _note_cleanup_error(primary, "savepoint rollback", error)
            raise primary

    def _visibility_filter(self, *, include_long_term: bool):
        if self._context.session_id is None:
            return memory_entries.c.session_id.is_(None)
        if include_long_term:
            return or_(
                memory_entries.c.session_id == self._context.session_id,
                memory_entries.c.session_id.is_(None),
            )
        return memory_entries.c.session_id == self._context.session_id

    def _exact_scope_filter(self, target_session_id: str | None):
        if target_session_id is None:
            return memory_entries.c.session_id.is_(None)
        return memory_entries.c.session_id == target_session_id

    async def list_long_term(
        self,
        limit: int = 100,
        *,
        include_superseded: bool = False,
        include_resolved: bool = True,
    ) -> list[MemoryEntry]:
        filters = [
            memory_entries.c.tenant_id == self._context.tenant_id,
            memory_entries.c.workspace_id == self._context.workspace_id,
            memory_entries.c.session_id.is_(None),
            memory_entries.c.type.not_in(
                ("tool_result", "run_event", "run_journal", "run_usage", "tenant_usage", "run_queue")
            ),
        ]
        statement = (
            select(
                memory_entries.c.id,
                memory_entries.c.content,
                memory_entries.c.type,
                memory_entries.c.session_id,
                memory_entries.c.role,
                memory_entries.c.turn_index,
                memory_entries.c.created_at,
                memory_entries.c.metadata_json,
            )
            .where(*filters)
            .order_by(
                memory_entries.c.created_at.desc(),
                memory_entries.c.id.desc(),
            )
            .limit(max(1, min(limit, 500)))
        )
        result = await self._conn.execute(statement)
        rows = [MemoryEntry.from_row(row) for row in result.mappings().all()]
        if not include_superseded:
            rows = [item for item in rows if not _is_superseded(item)]
        if not include_resolved:
            rows = [item for item in rows if not _is_resolved(item)]
        return rows

    async def record_recalls(
        self,
        entry_ids: list[str],
        *,
        now_ms: int | None = None,
    ) -> None:
        unique_ids = [item for item in dict.fromkeys(entry_ids) if item]
        if not unique_ids:
            return
        if now_ms is not None:
            recalled_at = int(now_ms)
        else:
            recalled_at = int(
                (await self._conn.execute(select(self._dialect.db_now_ms()))).scalar_one()
            )
        for entry_id in unique_ids:
            existing = await self._get_row(entry_id, None, for_update=False)
            if existing is None or _is_superseded(existing) or _is_resolved(existing):
                continue
            meta = dict(existing.metadata)
            try:
                prev_hits = max(0, int(meta.get("hit_count", 0)))
            except (TypeError, ValueError):
                prev_hits = 0
            meta["hit_count"] = prev_hits + 1
            meta["last_recalled_at_ms"] = recalled_at
            await self._full_scope_update(
                entry_id,
                None,
                {
                    "metadata_json": json.dumps(meta, sort_keys=True, separators=(",", ":")),
                },
            )

    async def update_long_term(
        self,
        entry_id: str,
        *,
        content: str | None = None,
        entry_type: str | None = None,
        metadata: dict[str, object] | None = None,
    ) -> MemoryEntry | None:
        existing = await self._get_row(entry_id, None, for_update=False)
        if existing is None:
            return None
        updated_content = existing.content if content is None else content
        updated_type = existing.type if entry_type is None else entry_type
        updated_metadata = existing.metadata if metadata is None else dict(metadata)
        await self._full_scope_update(
            entry_id,
            None,
            {
                "content": updated_content,
                "type": updated_type,
                "metadata_json": json.dumps(updated_metadata, sort_keys=True, separators=(",", ":")),
            },
        )
        return await self._get_row(entry_id, None)

    async def delete_long_term(self, entry_id: str) -> bool:
        result = await self._conn.execute(
            delete(memory_entries).where(
                memory_entries.c.tenant_id == self._context.tenant_id,
                memory_entries.c.workspace_id == self._context.workspace_id,
                memory_entries.c.id == entry_id,
                memory_entries.c.session_id.is_(None),
            )
        )
        return (result.rowcount or 0) > 0
