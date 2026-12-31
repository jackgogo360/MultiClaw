from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import cast
from uuid import uuid4

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from multiclaw.auth.models import (
    MAX_VERIFICATION_FAILURES_PER_CODE,
    UserRecord,
    VerificationCodeRecord,
    WorkspaceRecord,
    _encode_verification_code_digest,
    _parse_verification_code_digest,
    digests_match,
)
from multiclaw.storage.dialect import MySQLDialect, SQLiteDialect
from multiclaw.secrets.envelope import EncryptedSecretRecord
from multiclaw.storage.schema import (
    mobile_push_devices,
    mobile_sessions,
    users,
    verification_codes,
    workspaces,
)
from multiclaw.tenancy.context import TenantContext


Dialect = SQLiteDialect | MySQLDialect


class BootstrapProbeError(RuntimeError):
    pass


def _note_cleanup_error(primary: BaseException, phase: str, error: BaseException) -> None:
    primary.add_note(f"{phase} cleanup failed: {type(error).__name__}: {error}")


@dataclass(slots=True)
class _ConnectionBoundRepository:
    _conn: AsyncConnection
    _dialect: Dialect

    @property
    def connection(self) -> AsyncConnection:
        return self._conn


class VerificationCodeRepository(_ConnectionBoundRepository):
    def __init__(self, conn: AsyncConnection, dialect: Dialect) -> None:
        super().__init__(conn, dialect)
        self._cleanup_registrar: Callable[[str, Callable[[], Awaitable[None]]], None] | None = None
        self._rate_limit_lock_name: str | None = None

    def attach_cleanup_registrar(
        self,
        registrar: Callable[[str, Callable[[], Awaitable[None]]], None],
    ) -> None:
        self._cleanup_registrar = registrar

    async def acquire_rate_limit_lock(
        self,
        *,
        email: str,
        purpose: str,
        timeout_seconds: int = 30,
    ) -> None:
        if self._rate_limit_lock_name is not None:
            return
        lock_name = await self._dialect.acquire_verification_codes_lock(
            self._conn,
            purpose=purpose,
            email=email,
            timeout_seconds=timeout_seconds,
        )
        if lock_name is None:
            return
        self._rate_limit_lock_name = lock_name
        if self._cleanup_registrar is None:
            return

        async def release_lock() -> None:
            assert self._rate_limit_lock_name is not None
            lock_name = self._rate_limit_lock_name
            self._rate_limit_lock_name = None
            await self._dialect.release_verification_codes_lock(self._conn, lock_name)

        self._cleanup_registrar("release verification code lock", release_lock)

    async def count_recent_codes(self, email: str, *, purpose: str, window_ms: int) -> int:
        result = await self._conn.execute(
            select(func.count())
            .select_from(verification_codes)
            .where(
                verification_codes.c.email == email,
                verification_codes.c.purpose == purpose,
                verification_codes.c.created_at > self._dialect.db_now_ms() - window_ms,
            )
        )
        return int(result.scalar_one())

    async def issue_code(
        self,
        *,
        email: str,
        purpose: str,
        code_digest: str,
        ttl_seconds: int,
    ) -> str:
        await self.acquire_rate_limit_lock(email=email, purpose=purpose)
        code_id = str(uuid4())
        now_ms = await self.db_now_ms()
        latest_created_at_result = await self._conn.execute(
            select(func.max(verification_codes.c.created_at)).where(
                verification_codes.c.email == email,
                verification_codes.c.purpose == purpose,
            )
        )
        latest_created_at = cast(int | None, latest_created_at_result.scalar_one())
        created_at = now_ms if latest_created_at is None else max(now_ms, latest_created_at + 1)
        await self._conn.execute(
            insert(verification_codes).values(
                id=code_id,
                email=email,
                code_digest=code_digest,
                purpose=purpose,
                expires_at=now_ms + ttl_seconds * 1000,
                used_at=None,
                created_at=created_at,
            )
        )
        return code_id

    async def delete_code_by_id(
        self,
        *,
        code_id: str,
        email: str,
        purpose: str,
    ) -> bool:
        result = await self._conn.execute(
            delete(verification_codes).where(
                verification_codes.c.id == code_id,
                verification_codes.c.email == email,
                verification_codes.c.purpose == purpose,
                verification_codes.c.used_at.is_(None),
            )
        )
        return cast(int | None, result.rowcount) == 1

    async def consume_latest_code(
        self,
        *,
        email: str,
        purpose: str,
        code_digest: str,
    ) -> VerificationCodeRecord | None:
        await self.acquire_rate_limit_lock(email=email, purpose=purpose)
        result = await self._conn.execute(
            select(
                verification_codes.c.id,
                verification_codes.c.email,
                verification_codes.c.code_digest,
                verification_codes.c.purpose,
                verification_codes.c.expires_at,
                verification_codes.c.used_at,
                verification_codes.c.created_at,
            )
            .where(
                verification_codes.c.email == email,
                verification_codes.c.purpose == purpose,
                verification_codes.c.expires_at > self._dialect.db_now_ms(),
            )
            .order_by(verification_codes.c.created_at.desc(), verification_codes.c.id.desc())
            .limit(1)
        )
        row = result.mappings().first()
        if row is None:
            return None
        record = VerificationCodeRecord.from_row(row)
        if record.used_at is not None:
            return None
        digest_state = _parse_verification_code_digest(record.code_digest)
        if digest_state is None:
            return None
        if digests_match(digest_state.base_digest, code_digest):
            updated = await self._conn.execute(
                update(verification_codes)
                .where(
                    verification_codes.c.id == record.id,
                    verification_codes.c.code_digest == record.code_digest,
                    verification_codes.c.used_at.is_(None),
                    verification_codes.c.expires_at > self._dialect.db_now_ms(),
                )
                .values(used_at=self._dialect.db_now_ms())
            )
            if cast(int | None, updated.rowcount) != 1:
                return None
            return record

        next_failures = digest_state.failures + 1
        updated_values: dict[str, object] = {
            "code_digest": _encode_verification_code_digest(
                digest_state.base_digest,
                failures=min(next_failures, MAX_VERIFICATION_FAILURES_PER_CODE),
            )
        }
        if next_failures >= MAX_VERIFICATION_FAILURES_PER_CODE:
            updated_values["used_at"] = self._dialect.db_now_ms()
        updated = await self._conn.execute(
            update(verification_codes)
            .where(
                verification_codes.c.id == record.id,
                verification_codes.c.code_digest == record.code_digest,
                verification_codes.c.used_at.is_(None),
                verification_codes.c.expires_at > self._dialect.db_now_ms(),
            )
            .values(**updated_values)
        )
        if cast(int | None, updated.rowcount) != 1:
            return None
        return None

    async def db_now_ms(self) -> int:
        result = await self._conn.execute(select(self._dialect.db_now_ms()))
        return int(result.scalar_one())

    async def delete_expired_codes(self) -> int:
        result = await self._conn.execute(
            delete(verification_codes).where(
                verification_codes.c.expires_at <= self._dialect.db_now_ms()
            )
        )
        return int(result.rowcount or 0)


class AuthUserRepository(_ConnectionBoundRepository):
    async def get_by_id(self, user_id: str) -> UserRecord | None:
        result = await self._conn.execute(
            select(
                users.c.id,
                users.c.email,
                users.c.status,
                users.c.default_workspace_id,
                users.c.auth_epoch,
                users.c.created_at,
                users.c.updated_at,
            )
            .where(users.c.id == user_id)
            .limit(1)
        )
        row = result.mappings().first()
        return None if row is None else UserRecord.from_row(row)

    async def create_user_with_default_workspace(
        self,
        email: str,
        *,
        fail_after_workspace: bool = False,
    ) -> UserRecord:
        normalized_email = email.strip().lower()
        user_id = str(uuid4())
        workspace_id = str(uuid4())
        now_ms = self._dialect.db_now_ms()
        savepoint = await self._conn.begin_nested()

        try:
            await self._conn.execute(
                insert(users).values(
                    id=user_id,
                    email=normalized_email,
                    auth_epoch=0,
                    default_workspace_id=None,
                    status="active",
                    purge_after=None,
                    created_at=now_ms,
                    updated_at=now_ms,
                    disabled_at=None,
                    purge_requested_at=None,
                )
            )
            await self._conn.execute(
                insert(workspaces).values(
                    id=workspace_id,
                    tenant_id=user_id,
                    slug="default",
                    name="Default",
                    status="active",
                    created_at=now_ms,
                    updated_at=now_ms,
                )
            )

            if fail_after_workspace:
                raise BootstrapProbeError("fail_after_workspace")

            await self._conn.execute(
                update(users)
                .where(users.c.id == user_id)
                .values(default_workspace_id=workspace_id, updated_at=now_ms)
            )
            await savepoint.commit()
        except IntegrityError as primary:
            if not await self._rollback_savepoint(savepoint, primary):
                raise primary
            return await self._get_existing_bootstrapped_user(normalized_email)
        except BaseException as primary:
            await self._rollback_savepoint(savepoint, primary)
            raise primary

        return await self._get_existing_bootstrapped_user(normalized_email)

    async def _rollback_savepoint(
        self,
        savepoint,
        primary: BaseException | None,
    ) -> bool:
        if not savepoint.is_active:
            return True
        try:
            await savepoint.rollback()
        except BaseException as error:
            if primary is None:
                raise
            _note_cleanup_error(primary, "savepoint rollback", error)
            return False
        return True

    async def _get_existing_bootstrapped_user(self, email: str) -> UserRecord:
        result = await self._conn.execute(
            select(
                users.c.id,
                users.c.email,
                users.c.status,
                users.c.default_workspace_id,
                users.c.auth_epoch,
                users.c.created_at,
                users.c.updated_at,
            )
            .select_from(
                users.join(
                    workspaces,
                    (workspaces.c.tenant_id == users.c.id)
                    & (workspaces.c.id == users.c.default_workspace_id),
                )
            )
            .where(
                users.c.email == email,
                users.c.status == "active",
                users.c.default_workspace_id.is_not(None),
                workspaces.c.slug == "default",
                workspaces.c.status == "active",
            )
            .limit(1)
        )
        row = result.mappings().first()
        if row is None:
            raw_user = await self._conn.execute(
                select(users.c.id).where(users.c.email == email).limit(1)
            )
            if raw_user.scalar_one_or_none() is not None:
                raise RuntimeError("existing user is not fully bootstrapped")
            raise RuntimeError("user bootstrap did not persist")
        return UserRecord.from_row(row)


@dataclass(slots=True)
class TenantUserRepository(_ConnectionBoundRepository):
    _context: TenantContext

    async def get_current(self) -> UserRecord:
        result = await self._conn.execute(
            select(
                users.c.id,
                users.c.email,
                users.c.status,
                users.c.default_workspace_id,
                users.c.auth_epoch,
                users.c.created_at,
                users.c.updated_at,
            )
            .select_from(users.join(workspaces, workspaces.c.tenant_id == users.c.id))
            .where(
                users.c.id == self._context.tenant_id,
                workspaces.c.tenant_id == self._context.tenant_id,
                workspaces.c.id == self._context.workspace_id,
            )
            .limit(1)
        )
        row = result.mappings().one()
        return UserRecord.from_row(row)


@dataclass(slots=True)
class WorkspaceRepository(_ConnectionBoundRepository):
    _context: TenantContext

    async def get_current(self) -> WorkspaceRecord:
        result = await self._conn.execute(
            select(
                workspaces.c.id,
                workspaces.c.tenant_id,
                workspaces.c.slug,
                workspaces.c.name,
                workspaces.c.status,
                workspaces.c.created_at,
                workspaces.c.updated_at,
            )
            .where(
                workspaces.c.tenant_id == self._context.tenant_id,
                workspaces.c.id == self._context.workspace_id,
            )
            .limit(1)
        )
        row = result.mappings().one()
        return WorkspaceRecord.from_row(row)


@dataclass(frozen=True, slots=True)
class MobilePushDeviceRecord:
    device_id: str
    user_id: str
    mobile_session_id: str
    platform: str
    provider: str
    events: tuple[str, ...]
    enabled: bool
    token_digest: str
    secret_id: str
    envelope: EncryptedSecretRecord
    created_at: int
    updated_at: int


def _push_device_from_row(m: object) -> MobilePushDeviceRecord:
    row = cast(dict, m)
    return MobilePushDeviceRecord(
        device_id=str(row["device_id"]),
        user_id=str(row["user_id"]),
        mobile_session_id=str(row["mobile_session_id"]),
        platform=str(row["platform"]),
        provider=str(row["provider"]),
        events=tuple(str(e) for e in json.loads(row["events_json"] or "[]")),
        enabled=bool(int(row["enabled"])),
        token_digest=str(row["token_digest"]),
        secret_id=str(row["secret_id"]),
        envelope=EncryptedSecretRecord(
            key_provider_name=str(row["key_provider_name"]),
            format_version=int(row["format_version"]),
            algorithm=str(row["algorithm"]),
            key_version=int(row["key_version"]),
            nonce=bytes(row["nonce"]),
            ciphertext=bytes(row["ciphertext"]),
        ),
        created_at=int(row["created_at"]),
        updated_at=int(row["updated_at"]),
    )


class MobilePushDeviceRepository(_ConnectionBoundRepository):
    """Push registrations; at most one per mobile session and one per token."""

    async def upsert(
        self,
        *,
        user_id: str,
        mobile_session_id: str,
        platform: str,
        provider: str,
        events: tuple[str, ...],
        token_digest: str,
        secret_id: str,
        envelope: EncryptedSecretRecord,
    ) -> MobilePushDeviceRecord:
        now_ms = await self._db_now_ms()
        # A token re-registered from a new login moves to the new device session.
        await self._conn.execute(
            delete(mobile_push_devices).where(
                mobile_push_devices.c.token_digest == token_digest,
                mobile_push_devices.c.mobile_session_id != mobile_session_id,
            )
        )
        values = {
            "platform": platform,
            "provider": provider,
            "events_json": json.dumps(list(events)),
            "enabled": 1,
            "token_digest": token_digest,
            "secret_id": secret_id,
            "key_provider_name": envelope.key_provider_name,
            "format_version": envelope.format_version,
            "algorithm": envelope.algorithm,
            "key_version": envelope.key_version,
            "nonce": envelope.nonce,
            "ciphertext": envelope.ciphertext,
            "updated_at": now_ms,
        }
        existing = await self.get_for_session(mobile_session_id=mobile_session_id, user_id=user_id)
        if existing is not None:
            await self._conn.execute(
                update(mobile_push_devices)
                .where(mobile_push_devices.c.device_id == existing.device_id)
                .values(**values)
            )
            device_id = existing.device_id
        else:
            device_id = str(uuid4())
            await self._conn.execute(
                insert(mobile_push_devices).values(
                    device_id=device_id,
                    user_id=user_id,
                    mobile_session_id=mobile_session_id,
                    created_at=now_ms,
                    **values,
                )
            )
        record = await self.get(device_id=device_id, user_id=user_id)
        assert record is not None
        return record

    async def get(self, *, device_id: str, user_id: str) -> MobilePushDeviceRecord | None:
        result = await self._conn.execute(
            select(mobile_push_devices).where(
                mobile_push_devices.c.device_id == device_id,
                mobile_push_devices.c.user_id == user_id,
            )
        )
        row = result.mappings().first()
        return None if row is None else _push_device_from_row(row)

    async def get_for_session(self, *, mobile_session_id: str, user_id: str) -> MobilePushDeviceRecord | None:
        result = await self._conn.execute(
            select(mobile_push_devices).where(
                mobile_push_devices.c.mobile_session_id == mobile_session_id,
                mobile_push_devices.c.user_id == user_id,
            )
        )
        row = result.mappings().first()
        return None if row is None else _push_device_from_row(row)

    async def update_preferences(
        self,
        *,
        device_id: str,
        user_id: str,
        enabled: bool | None = None,
        events: tuple[str, ...] | None = None,
    ) -> MobilePushDeviceRecord | None:
        values: dict[str, object] = {"updated_at": await self._db_now_ms()}
        if enabled is not None:
            values["enabled"] = 1 if enabled else 0
        if events is not None:
            values["events_json"] = json.dumps(list(events))
        result = await self._conn.execute(
            update(mobile_push_devices)
            .where(
                mobile_push_devices.c.device_id == device_id,
                mobile_push_devices.c.user_id == user_id,
            )
            .values(**values)
        )
        if not result.rowcount:
            return None
        return await self.get(device_id=device_id, user_id=user_id)

    async def delete(self, *, device_id: str, user_id: str) -> bool:
        result = await self._conn.execute(
            delete(mobile_push_devices).where(
                mobile_push_devices.c.device_id == device_id,
                mobile_push_devices.c.user_id == user_id,
            )
        )
        return bool(result.rowcount)

    async def delete_for_session(self, *, mobile_session_id: str, user_id: str) -> None:
        await self._conn.execute(
            delete(mobile_push_devices).where(
                mobile_push_devices.c.mobile_session_id == mobile_session_id,
                mobile_push_devices.c.user_id == user_id,
            )
        )

    async def disable(self, *, device_id: str) -> None:
        await self._conn.execute(
            update(mobile_push_devices)
            .where(mobile_push_devices.c.device_id == device_id)
            .values(enabled=0, updated_at=await self._db_now_ms())
        )

    async def list_deliverable(self, *, user_id: str, event: str) -> list[MobilePushDeviceRecord]:
        """Enabled devices whose mobile session is still active and subscribed to ``event``."""
        now_ms = await self._db_now_ms()
        result = await self._conn.execute(
            select(mobile_push_devices)
            .join(
                mobile_sessions,
                mobile_sessions.c.session_id == mobile_push_devices.c.mobile_session_id,
            )
            .where(
                mobile_push_devices.c.user_id == user_id,
                mobile_push_devices.c.enabled == 1,
                mobile_sessions.c.user_id == user_id,
                mobile_sessions.c.revoked_at.is_(None),
                mobile_sessions.c.expires_at > now_ms,
            )
        )
        records = [_push_device_from_row(row) for row in result.mappings()]
        return [record for record in records if event in record.events]

    async def _db_now_ms(self) -> int:
        result = await self._conn.execute(select(self._dialect.db_now_ms()))
        return int(result.scalar_one())


class MobileSessionRepository(_ConnectionBoundRepository):
    """Per-device revocable sessions backing mobile Bearer tokens."""

    async def create(
        self,
        *,
        user_id: str,
        device_name: str,
        platform: str,
        ttl_seconds: int,
    ) -> tuple[str, int]:
        now_ms = await self._db_now_ms()
        session_id = str(uuid4())
        expires_at = now_ms + ttl_seconds * 1000
        await self._conn.execute(
            insert(mobile_sessions).values(
                session_id=session_id,
                user_id=user_id,
                device_name=device_name,
                platform=platform,
                created_at=now_ms,
                expires_at=expires_at,
                revoked_at=None,
            )
        )
        return session_id, expires_at

    async def is_active(self, *, session_id: str, user_id: str) -> bool:
        now_ms = await self._db_now_ms()
        result = await self._conn.execute(
            select(mobile_sessions.c.session_id)
            .where(
                mobile_sessions.c.session_id == session_id,
                mobile_sessions.c.user_id == user_id,
                mobile_sessions.c.revoked_at.is_(None),
                mobile_sessions.c.expires_at > now_ms,
            )
            .limit(1)
        )
        return result.first() is not None

    async def platform_for(self, *, session_id: str, user_id: str) -> str:
        result = await self._conn.execute(
            select(mobile_sessions.c.platform).where(
                mobile_sessions.c.session_id == session_id,
                mobile_sessions.c.user_id == user_id,
            )
        )
        return str(result.scalar_one())

    async def revoke(self, *, session_id: str, user_id: str) -> bool:
        now_ms = await self._db_now_ms()
        result = await self._conn.execute(
            update(mobile_sessions)
            .where(
                mobile_sessions.c.session_id == session_id,
                mobile_sessions.c.user_id == user_id,
                mobile_sessions.c.revoked_at.is_(None),
            )
            .values(revoked_at=now_ms)
        )
        return bool(result.rowcount)

    async def _db_now_ms(self) -> int:
        result = await self._conn.execute(select(self._dialect.db_now_ms()))
        return int(result.scalar_one())
