from __future__ import annotations

import hmac
import json
from typing import Any, Mapping
from uuid import uuid4

from sqlalchemy import and_, delete, func, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from multiclaw.im.models import (
    BindingRecord,
    IMGatewayRecord,
    ShortApprovalRecord,
)
from multiclaw.im.pairing import MAX_PAIRING_ATTEMPTS
from multiclaw.secrets.envelope import EncryptedSecretRecord
from multiclaw.storage.dialect import MySQLDialect, SQLiteDialect
from multiclaw.storage.schema import (
    im_bindings,
    im_gateways,
    im_inbound_events,
    im_pairing_codes,
    im_short_approvals,
)
from multiclaw.tenancy import TenantContext


def _parse_config(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        loaded = json.loads(raw)
    except ValueError:
        return {}
    return dict(loaded) if isinstance(loaded, dict) else {}


def _gateway_from_row(row: Mapping[str, Any]) -> IMGatewayRecord:
    return IMGatewayRecord(
        gateway_id=str(row["gateway_id"]),
        tenant_id=str(row["tenant_id"]),
        workspace_id=str(row["workspace_id"]),
        platform=str(row["platform"]),
        transport_mode=str(row["transport_mode"]),
        name=str(row["name"]),
        enabled=bool(int(row["enabled"])),
        allow_group_mentions=bool(int(row["allow_group_mentions"])),
        config=_parse_config(row["config_json"]),
        secret_id=str(row["secret_id"]),
        key_provider_name=str(row["key_provider_name"]),
        format_version=int(row["format_version"]),
        algorithm=str(row["algorithm"]),
        key_version=int(row["key_version"]),
        nonce=bytes(row["nonce"]),
        ciphertext=bytes(row["ciphertext"]),
        credential_preview=str(row["credential_preview"]),
        status=str(row["status"]),
        last_error_code=None if row["last_error_code"] is None else str(row["last_error_code"]),
        created_at=int(row["created_at"]),
        updated_at=int(row["updated_at"]),
    )


def _binding_from_row(row: Mapping[str, Any]) -> BindingRecord:
    return BindingRecord(
        binding_id=str(row["binding_id"]),
        tenant_id=str(row["tenant_id"]),
        workspace_id=str(row["workspace_id"]),
        gateway_id=str(row["gateway_id"]),
        platform=str(row["platform"]),
        external_user_id=str(row["external_user_id"]),
        external_chat_id=str(row["external_chat_id"]),
        chat_scope=str(row["chat_scope"]),
        active_session_id=(
            None if row["active_session_id"] is None else str(row["active_session_id"])
        ),
        status=str(row["status"]),
        created_at=int(row["created_at"]),
        updated_at=int(row["updated_at"]),
    )


def _short_approval_from_row(row: Mapping[str, Any]) -> ShortApprovalRecord:
    return ShortApprovalRecord(
        challenge_id=str(row["challenge_id"]),
        tenant_id=str(row["tenant_id"]),
        workspace_id=str(row["workspace_id"]),
        gateway_id=str(row["gateway_id"]),
        binding_id=str(row["binding_id"]),
        short_code=str(row["short_code"]),
        target_kind=str(row["target_kind"]),
        target_id=str(row["target_id"]),
        target_version=int(row["target_version"]),
        session_id=str(row["session_id"]),
        run_id=None if row["run_id"] is None else str(row["run_id"]),
        status=str(row["status"]),
        expires_at=int(row["expires_at"]),
        created_at=int(row["created_at"]),
    )


class IMSystemRepository:
    """System-level lookups for gateway lifecycle and public callback signature routing."""

    def __init__(self, conn: AsyncConnection, dialect: SQLiteDialect | MySQLDialect) -> None:
        self._conn = conn
        self._dialect = dialect

    async def get_gateway_by_id(self, gateway_id: str) -> IMGatewayRecord | None:
        row = (
            await self._conn.execute(
                select(im_gateways).where(im_gateways.c.gateway_id == gateway_id)
            )
        ).mappings().first()
        return None if row is None else _gateway_from_row(row)

    async def list_enabled_long_conn_gateways(self) -> list[IMGatewayRecord]:
        rows = (
            await self._conn.execute(
                select(im_gateways)
                .where(
                    im_gateways.c.enabled == 1,
                    im_gateways.c.transport_mode == "long_conn",
                )
                .order_by(im_gateways.c.created_at.asc())
            )
        ).mappings().all()
        return [_gateway_from_row(row) for row in rows]

    async def update_gateway_status(
        self,
        gateway_id: str,
        *,
        status: str,
        last_error_code: str | None = None,
    ) -> None:
        await self._conn.execute(
            update(im_gateways)
            .where(im_gateways.c.gateway_id == gateway_id)
            .values(
                status=status,
                last_error_code=last_error_code,
                updated_at=self._dialect.db_now_ms(),
            )
        )

    async def mark_tenant_gateways_disconnected(self, tenant_id: str) -> None:
        await self._conn.execute(
            update(im_gateways)
            .where(im_gateways.c.tenant_id == tenant_id)
            .values(
                status="disconnected",
                updated_at=self._dialect.db_now_ms(),
            )
        )


class IMRepository:
    """Tenant/workspace-scoped repository for IM gateways, pairing codes, bindings, and events."""

    def __init__(
        self,
        conn: AsyncConnection,
        dialect: SQLiteDialect | MySQLDialect,
        context: TenantContext,
    ) -> None:
        self._conn = conn
        self._dialect = dialect
        self._context = context

    def _scope_where(self, table: Any) -> Any:
        return and_(
            table.c.tenant_id == self._context.tenant_id,
            table.c.workspace_id == self._context.workspace_id,
        )

    # ── Gateways ─────────────────────────────────────────────────────────────

    async def count_gateways(self) -> int:
        count = await self._conn.scalar(
            select(func.count())
            .select_from(im_gateways)
            .where(self._scope_where(im_gateways))
        )
        return int(count or 0)

    async def list_gateways(self) -> list[IMGatewayRecord]:
        rows = (
            await self._conn.execute(
                select(im_gateways)
                .where(self._scope_where(im_gateways))
                .order_by(im_gateways.c.created_at.desc())
            )
        ).mappings().all()
        return [_gateway_from_row(row) for row in rows]

    async def get_gateway(self, gateway_id: str) -> IMGatewayRecord | None:
        row = (
            await self._conn.execute(
                select(im_gateways).where(
                    self._scope_where(im_gateways),
                    im_gateways.c.gateway_id == gateway_id,
                )
            )
        ).mappings().first()
        return None if row is None else _gateway_from_row(row)

    async def create_gateway(
        self,
        *,
        gateway_id: str,
        platform: str,
        transport_mode: str,
        name: str,
        secret_id: str,
        envelope: EncryptedSecretRecord,
        credential_preview: str,
        config: dict[str, Any] | None = None,
        enabled: bool = True,
        allow_group_mentions: bool = False,
        status: str = "disconnected",
    ) -> IMGatewayRecord:
        now_ms = self._dialect.db_now_ms()
        config_json = json.dumps(config or {}, separators=(",", ":"), sort_keys=True)
        await self._conn.execute(
            insert(im_gateways).values(
                gateway_id=gateway_id,
                tenant_id=self._context.tenant_id,
                workspace_id=self._context.workspace_id,
                platform=platform,
                transport_mode=transport_mode,
                name=name,
                enabled=1 if enabled else 0,
                allow_group_mentions=1 if allow_group_mentions else 0,
                config_json=config_json,
                secret_id=secret_id,
                key_provider_name=envelope.key_provider_name,
                format_version=envelope.format_version,
                algorithm=envelope.algorithm,
                key_version=envelope.key_version,
                nonce=envelope.nonce,
                ciphertext=envelope.ciphertext,
                credential_preview=credential_preview,
                status=status,
                last_error_code=None,
                created_at=now_ms,
                updated_at=now_ms,
            )
        )
        saved = await self.get_gateway(gateway_id)
        assert saved is not None
        return saved

    async def update_gateway(
        self,
        gateway_id: str,
        *,
        name: str | None = None,
        transport_mode: str | None = None,
        enabled: bool | None = None,
        allow_group_mentions: bool | None = None,
        config: dict[str, Any] | None = None,
        secret_id: str | None = None,
        envelope: EncryptedSecretRecord | None = None,
        credential_preview: str | None = None,
        status: str | None = None,
        last_error_code: str | None = None,
        clear_error: bool = False,
    ) -> IMGatewayRecord | None:
        values: dict[str, object] = {"updated_at": self._dialect.db_now_ms()}
        if name is not None:
            values["name"] = name
        if transport_mode is not None:
            values["transport_mode"] = transport_mode
        if enabled is not None:
            values["enabled"] = 1 if enabled else 0
        if allow_group_mentions is not None:
            values["allow_group_mentions"] = 1 if allow_group_mentions else 0
        if config is not None:
            values["config_json"] = json.dumps(config, separators=(",", ":"), sort_keys=True)
        if secret_id is not None and envelope is not None:
            values["secret_id"] = secret_id
            values["key_provider_name"] = envelope.key_provider_name
            values["format_version"] = envelope.format_version
            values["algorithm"] = envelope.algorithm
            values["key_version"] = envelope.key_version
            values["nonce"] = envelope.nonce
            values["ciphertext"] = envelope.ciphertext
        if credential_preview is not None:
            values["credential_preview"] = credential_preview
        if status is not None:
            values["status"] = status
        if clear_error:
            values["last_error_code"] = None
        elif last_error_code is not None:
            values["last_error_code"] = last_error_code

        result = await self._conn.execute(
            update(im_gateways)
            .where(
                self._scope_where(im_gateways),
                im_gateways.c.gateway_id == gateway_id,
            )
            .values(**values)
        )
        if int(result.rowcount or 0) != 1:
            return None
        return await self.get_gateway(gateway_id)

    async def delete_gateway(self, gateway_id: str) -> bool:
        await self._conn.execute(
            delete(im_inbound_events).where(
                self._scope_where(im_inbound_events),
                im_inbound_events.c.gateway_id == gateway_id,
            )
        )
        await self._conn.execute(
            delete(im_short_approvals).where(
                self._scope_where(im_short_approvals),
                im_short_approvals.c.gateway_id == gateway_id,
            )
        )
        await self._conn.execute(
            delete(im_bindings).where(
                self._scope_where(im_bindings),
                im_bindings.c.gateway_id == gateway_id,
            )
        )
        await self._conn.execute(
            delete(im_pairing_codes).where(
                self._scope_where(im_pairing_codes),
                im_pairing_codes.c.gateway_id == gateway_id,
            )
        )
        result = await self._conn.execute(
            delete(im_gateways).where(
                self._scope_where(im_gateways),
                im_gateways.c.gateway_id == gateway_id,
            )
        )
        return int(result.rowcount or 0) > 0

    async def _now_ms(self) -> int:
        val = await self._conn.scalar(select(self._dialect.db_now_ms()))
        return int(val or 0)

    # ── Pairing codes ────────────────────────────────────────────────────────

    async def create_pairing_code(
        self,
        *,
        gateway_id: str,
        code_digest: str,
        ttl_ms: int,
    ) -> tuple[str, int]:
        now_ms = await self._now_ms()
        expires_at = now_ms + max(1_000, ttl_ms)
        # Invalidate prior unconsumed codes for this gateway so at most one code is active.
        await self._conn.execute(
            update(im_pairing_codes)
            .where(
                self._scope_where(im_pairing_codes),
                im_pairing_codes.c.gateway_id == gateway_id,
                im_pairing_codes.c.consumed_at.is_(None),
            )
            .values(consumed_at=now_ms)
        )
        pairing_id = str(uuid4())
        await self._conn.execute(
            insert(im_pairing_codes).values(
                pairing_id=pairing_id,
                tenant_id=self._context.tenant_id,
                workspace_id=self._context.workspace_id,
                gateway_id=gateway_id,
                code_digest=code_digest,
                expires_at=expires_at,
                attempts=0,
                consumed_at=None,
                created_at=now_ms,
            )
        )
        return pairing_id, expires_at

    async def verify_and_consume_pairing_code(
        self,
        *,
        gateway_id: str,
        candidate_digest: str,
        max_attempts: int = MAX_PAIRING_ATTEMPTS,
    ) -> tuple[bool, str]:
        now_ms = await self._now_ms()
        row = (
            await self._conn.execute(
                select(im_pairing_codes)
                .where(
                    self._scope_where(im_pairing_codes),
                    im_pairing_codes.c.gateway_id == gateway_id,
                    im_pairing_codes.c.consumed_at.is_(None),
                )
                .order_by(im_pairing_codes.c.created_at.desc())
                .limit(1)
            )
        ).mappings().first()
        if row is None:
            return False, "no_active_code"
        if int(row["expires_at"]) <= now_ms:
            await self._conn.execute(
                update(im_pairing_codes)
                .where(
                    im_pairing_codes.c.pairing_id == row["pairing_id"],
                    im_pairing_codes.c.consumed_at.is_(None),
                )
                .values(consumed_at=now_ms)
            )
            return False, "expired"
        attempts = int(row["attempts"])
        if attempts >= max_attempts:
            return False, "locked"
        if hmac.compare_digest(str(row["code_digest"]), candidate_digest):
            result = await self._conn.execute(
                update(im_pairing_codes)
                .where(
                    im_pairing_codes.c.pairing_id == row["pairing_id"],
                    im_pairing_codes.c.consumed_at.is_(None),
                    im_pairing_codes.c.attempts == attempts,
                )
                .values(consumed_at=now_ms)
            )
            if int(result.rowcount or 0) == 1:
                return True, "bound"
            return False, "race_conflict"

        new_attempts = attempts + 1
        values: dict[str, object] = {"attempts": new_attempts}
        if new_attempts >= max_attempts:
            values["consumed_at"] = now_ms
        await self._conn.execute(
            update(im_pairing_codes)
            .where(
                im_pairing_codes.c.pairing_id == row["pairing_id"],
                im_pairing_codes.c.consumed_at.is_(None),
            )
            .values(**values)
        )
        return False, "locked" if new_attempts >= max_attempts else "invalid_code"

    # ── Bindings ─────────────────────────────────────────────────────────────

    async def list_bindings(
        self,
        *,
        gateway_id: str | None = None,
        include_revoked: bool = False,
    ) -> list[BindingRecord]:
        stmt = select(im_bindings).where(self._scope_where(im_bindings))
        if gateway_id is not None:
            stmt = stmt.where(im_bindings.c.gateway_id == gateway_id)
        if not include_revoked:
            stmt = stmt.where(im_bindings.c.status == "active")
        stmt = stmt.order_by(im_bindings.c.updated_at.desc())
        rows = (await self._conn.execute(stmt)).mappings().all()
        return [_binding_from_row(row) for row in rows]

    async def get_binding(self, binding_id: str) -> BindingRecord | None:
        row = (
            await self._conn.execute(
                select(im_bindings).where(
                    self._scope_where(im_bindings),
                    im_bindings.c.binding_id == binding_id,
                )
            )
        ).mappings().first()
        return None if row is None else _binding_from_row(row)

    async def get_active_binding(
        self,
        *,
        gateway_id: str,
        external_chat_id: str,
        external_user_id: str,
    ) -> BindingRecord | None:
        row = (
            await self._conn.execute(
                select(im_bindings).where(
                    self._scope_where(im_bindings),
                    im_bindings.c.gateway_id == gateway_id,
                    im_bindings.c.external_chat_id == external_chat_id,
                    im_bindings.c.external_user_id == external_user_id,
                    im_bindings.c.status == "active",
                )
            )
        ).mappings().first()
        return None if row is None else _binding_from_row(row)

    async def upsert_active_binding(
        self,
        *,
        gateway_id: str,
        platform: str,
        external_user_id: str,
        external_chat_id: str,
        chat_scope: str,
        active_session_id: str | None = None,
    ) -> BindingRecord:
        now_ms = self._dialect.db_now_ms()
        existing = (
            await self._conn.execute(
                select(im_bindings).where(
                    self._scope_where(im_bindings),
                    im_bindings.c.gateway_id == gateway_id,
                    im_bindings.c.external_chat_id == external_chat_id,
                    im_bindings.c.external_user_id == external_user_id,
                )
            )
        ).mappings().first()
        if existing is not None:
            binding_id = str(existing["binding_id"])
            values: dict[str, object] = {
                "platform": platform,
                "chat_scope": chat_scope,
                "status": "active",
                "updated_at": now_ms,
            }
            if active_session_id is not None:
                values["active_session_id"] = active_session_id
            await self._conn.execute(
                update(im_bindings)
                .where(
                    self._scope_where(im_bindings),
                    im_bindings.c.binding_id == binding_id,
                )
                .values(**values)
            )
            saved = await self.get_binding(binding_id)
            assert saved is not None
            return saved

        binding_id = str(uuid4())
        await self._conn.execute(
            insert(im_bindings).values(
                binding_id=binding_id,
                tenant_id=self._context.tenant_id,
                workspace_id=self._context.workspace_id,
                gateway_id=gateway_id,
                platform=platform,
                external_user_id=external_user_id,
                external_chat_id=external_chat_id,
                chat_scope=chat_scope,
                active_session_id=active_session_id,
                status="active",
                created_at=now_ms,
                updated_at=now_ms,
            )
        )
        saved = await self.get_binding(binding_id)
        assert saved is not None
        return saved

    async def set_binding_session(self, binding_id: str, session_id: str | None) -> BindingRecord | None:
        result = await self._conn.execute(
            update(im_bindings)
            .where(
                self._scope_where(im_bindings),
                im_bindings.c.binding_id == binding_id,
                im_bindings.c.status == "active",
            )
            .values(
                active_session_id=session_id,
                updated_at=self._dialect.db_now_ms(),
            )
        )
        if int(result.rowcount or 0) != 1:
            return None
        return await self.get_binding(binding_id)

    async def clear_session_bindings(self, session_id: str) -> None:
        await self._conn.execute(
            update(im_bindings)
            .where(
                self._scope_where(im_bindings),
                im_bindings.c.active_session_id == session_id,
            )
            .values(active_session_id=None, updated_at=self._dialect.db_now_ms())
        )

    async def revoke_binding(self, binding_id: str) -> bool:
        now_ms = self._dialect.db_now_ms()
        result = await self._conn.execute(
            update(im_bindings)
            .where(
                self._scope_where(im_bindings),
                im_bindings.c.binding_id == binding_id,
                im_bindings.c.status == "active",
            )
            .values(status="revoked", updated_at=now_ms)
        )
        if int(result.rowcount or 0) > 0:
            await self._conn.execute(
                update(im_short_approvals)
                .where(
                    self._scope_where(im_short_approvals),
                    im_short_approvals.c.binding_id == binding_id,
                    im_short_approvals.c.status == "pending",
                )
                .values(status="expired")
            )
            return True
        return False

    # ── Inbound event deduplication ──────────────────────────────────────────

    async def record_inbound_event_if_new(
        self,
        *,
        gateway_id: str,
        external_event_id: str,
        external_message_id: str | None = None,
        session_id: str | None = None,
        run_id: str | None = None,
        reply_message_id: str | None = None,
    ) -> tuple[bool, str | None]:
        row_id = str(uuid4())
        now_ms = self._dialect.db_now_ms()
        try:
            async with self._conn.begin_nested():
                await self._conn.execute(
                    insert(im_inbound_events).values(
                        id=row_id,
                        gateway_id=gateway_id,
                        tenant_id=self._context.tenant_id,
                        workspace_id=self._context.workspace_id,
                        external_event_id=external_event_id[:191],
                        external_message_id=None if external_message_id is None else external_message_id[:191],
                        session_id=session_id,
                        run_id=run_id,
                        reply_message_id=None if reply_message_id is None else reply_message_id[:191],
                        created_at=now_ms,
                    )
                )
            return True, row_id
        except IntegrityError:
            return False, None

    async def update_inbound_event_links(
        self,
        event_row_id: str,
        *,
        session_id: str | None = None,
        run_id: str | None = None,
        reply_message_id: str | None = None,
    ) -> None:
        values: dict[str, object] = {}
        if session_id is not None:
            values["session_id"] = session_id
        if run_id is not None:
            values["run_id"] = run_id
        if reply_message_id is not None:
            values["reply_message_id"] = reply_message_id[:191]
        if not values:
            return
        await self._conn.execute(
            update(im_inbound_events)
            .where(
                self._scope_where(im_inbound_events),
                im_inbound_events.c.id == event_row_id,
            )
            .values(**values)
        )

    # ── Short-code approval challenges (WeCom fallback / cross-platform) ─────

    async def create_short_approval(
        self,
        *,
        gateway_id: str,
        binding_id: str,
        short_code: str,
        target_kind: str,
        target_id: str,
        target_version: int,
        session_id: str,
        run_id: str | None,
        ttl_ms: int,
    ) -> ShortApprovalRecord:
        now_ms = await self._now_ms()
        challenge_id = str(uuid4())
        expires_at = now_ms + max(10_000, ttl_ms)
        # Expire stale short challenges for the same target if re-issued.
        await self._conn.execute(
            update(im_short_approvals)
            .where(
                self._scope_where(im_short_approvals),
                im_short_approvals.c.binding_id == binding_id,
                im_short_approvals.c.target_kind == target_kind,
                im_short_approvals.c.target_id == target_id,
                im_short_approvals.c.status == "pending",
            )
            .values(status="expired")
        )
        await self._conn.execute(
            insert(im_short_approvals).values(
                challenge_id=challenge_id,
                tenant_id=self._context.tenant_id,
                workspace_id=self._context.workspace_id,
                gateway_id=gateway_id,
                binding_id=binding_id,
                short_code=short_code.upper(),
                target_kind=target_kind,
                target_id=target_id,
                target_version=target_version,
                session_id=session_id,
                run_id=run_id,
                status="pending",
                expires_at=expires_at,
                created_at=now_ms,
            )
        )
        row = (
            await self._conn.execute(
                select(im_short_approvals).where(
                    self._scope_where(im_short_approvals),
                    im_short_approvals.c.challenge_id == challenge_id,
                )
            )
        ).mappings().one()
        return _short_approval_from_row(row)

    async def resolve_short_approval(
        self,
        *,
        binding_id: str,
        short_code: str,
    ) -> ShortApprovalRecord | None:
        now_ms = await self._now_ms()
        normalized = short_code.strip().upper()
        row = (
            await self._conn.execute(
                select(im_short_approvals).where(
                    self._scope_where(im_short_approvals),
                    im_short_approvals.c.binding_id == binding_id,
                    im_short_approvals.c.short_code == normalized,
                    im_short_approvals.c.status == "pending",
                )
            )
        ).mappings().first()
        if row is None:
            return None
        if int(row["expires_at"]) <= now_ms:
            await self._conn.execute(
                update(im_short_approvals)
                .where(
                    self._scope_where(im_short_approvals),
                    im_short_approvals.c.challenge_id == row["challenge_id"],
                    im_short_approvals.c.status == "pending",
                )
                .values(status="expired")
            )
            return None
        result = await self._conn.execute(
            update(im_short_approvals)
            .where(
                self._scope_where(im_short_approvals),
                im_short_approvals.c.challenge_id == row["challenge_id"],
                im_short_approvals.c.status == "pending",
            )
            .values(status="consumed")
        )
        if int(result.rowcount or 0) != 1:
            return None
        updated = (
            await self._conn.execute(
                select(im_short_approvals).where(
                    self._scope_where(im_short_approvals),
                    im_short_approvals.c.challenge_id == row["challenge_id"],
                )
            )
        ).mappings().one()
        return _short_approval_from_row(updated)
