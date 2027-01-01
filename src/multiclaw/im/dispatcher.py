from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from contextlib import suppress
import json
import logging
import secrets
import time
from typing import Any
from uuid import uuid4

from fastapi import HTTPException

from multiclaw.config.settings import Settings
from multiclaw.im.models import (
    BindingRecord,
    CardActionEvent,
    IMGatewayRecord,
    IM_SECRET_NAME,
    IM_SECRET_PROVIDER_KIND,
    InboundMessageEvent,
)
from multiclaw.im.pairing import derive_pairing_code_digest
from multiclaw.im.providers.base import IMProviderAdapter, IMProviderError, sanitize_im_text
from multiclaw.im.providers.feishu import FeishuProvider, build_feishu_markdown_card
from multiclaw.im.providers.slack import SlackProvider
from multiclaw.im.providers.wecom import WeComProvider
from multiclaw.im.repository import IMSystemRepository
from multiclaw.im.security import IMSecurityError
from multiclaw.memory.models import MemoryEntry
from multiclaw.planner.models import (
    MaterializeInitialPlan,
    PlanDecisionAction,
    PlanDecisionRequest,
    PlanNotFoundError,
    PlanTriggerMode,
    PlanningMode,
    PlanningRoute,
    PlanVersionConflictError,
)
from multiclaw.planner.policy import PlanningPolicy, PlanningUnavailableError
from multiclaw.planner.service import PlanningService
from multiclaw.runtime.background import BackgroundRunManager
from multiclaw.runtime.pool import RuntimeCapacityError, RuntimePool, RuntimeUnavailableError
from multiclaw.secrets.envelope import EnvelopeFields, SecretEnvelopeService
from multiclaw.secrets.keyring import DeploymentKeyring
from multiclaw.security.redaction import public_error_message, redact
from multiclaw.storage.engine import Database
from multiclaw.storage.repositories.plans import PlanRepository
from multiclaw.storage.repositories.workflow import WorkflowRepository
from multiclaw.storage.schema import agent_runs, approval_requests
from multiclaw.storage.uow import TenantUnitOfWork
from multiclaw.tenancy.context import TenantContext
from multiclaw.workflow.continuation import ContinuationState
from multiclaw.workflow.coordinator import WorkflowCoordinator
from multiclaw.workflow.models import (
    ApprovalStatus,
    InvalidTransitionError,
    RunLeaseHandle,
    RunStatus,
    TERMINAL_RUN_STATUSES,
    TenantRunQuotaError,
    VersionConflictError,
)
from sqlalchemy import select

logger = logging.getLogger(__name__)

_SHORT_CODE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"


def _generate_short_code(length: int = 4) -> str:
    return "".join(secrets.choice(_SHORT_CODE_ALPHABET) for _ in range(length))


def _is_group_allowed(gateway: IMGatewayRecord, chat_id: str) -> bool:
    if not gateway.allow_group_mentions:
        return False
    allowed = gateway.config.get("allowed_group_ids")
    if isinstance(allowed, list) and allowed:
        return chat_id in {str(item) for item in allowed}
    return True


def _build_remember_pattern(tool_name: str, input_payload_json: str) -> dict[str, Any]:
    try:
        args = json.loads(input_payload_json) if input_payload_json else {}
    except ValueError:
        args = {}
    if not isinstance(args, dict):
        return {}
    lowered = tool_name.lower()
    if lowered == "shell":
        cmd = str(args.get("command") or "").strip()
        if cmd:
            prefix = cmd.split()[0]
            return {"command_prefix": prefix}
    for key in ("path", "directory", "url"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return {key: val.strip()}
    return {}


class IMDispatcher:
    """Bridges verified IM events & interactive card callbacks to MultiClaw runs."""

    def __init__(
        self,
        *,
        database: Database,
        settings: Settings,
        runtime_pool: RuntimePool,
        secret_keyring: DeploymentKeyring | None,
        auth_signing_key: bytes,
        background_runs: BackgroundRunManager,
        providers: dict[str, IMProviderAdapter],
        recovery_worker: Any | None = None,
    ) -> None:
        self._database = database
        self._settings = settings
        self._runtime_pool = runtime_pool
        self._secret_keyring = secret_keyring
        self._auth_signing_key = auth_signing_key
        self._background_runs = background_runs
        self._providers = providers
        self._recovery_worker = recovery_worker
        self._tasks: set[asyncio.Task[Any]] = set()
        self._tenant_tasks: dict[str, set[asyncio.Task[Any]]] = {}
        self._closed = False

    def _spawn(self, coro: Any, *, tenant_id: str | None = None) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        if tenant_id is not None:
            bucket = self._tenant_tasks.setdefault(tenant_id, set())
            bucket.add(task)
        else:
            bucket = None

        def _cleanup(done_task: asyncio.Task[Any]) -> None:
            self._tasks.discard(done_task)
            if bucket is not None:
                bucket.discard(done_task)
                if not bucket and tenant_id is not None:
                    self._tenant_tasks.pop(tenant_id, None)

        task.add_done_callback(_cleanup)
        return task

    async def revoke_tenant(self, tenant_id: str) -> None:
        tasks = list(self._tenant_tasks.pop(tenant_id, ()))
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def close(self) -> None:
        self._closed = True
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._tenant_tasks.clear()

    def decrypt_gateway_credentials(self, gateway: IMGatewayRecord) -> dict[str, Any]:
        if self._secret_keyring is None:
            raise HTTPException(status_code=503, detail="secret storage unavailable")
        fields = EnvelopeFields(
            tenant_id=gateway.tenant_id,
            workspace_id=gateway.workspace_id,
            secret_id=gateway.secret_id,
            provider_kind=IM_SECRET_PROVIDER_KIND,
            provider_name=gateway.platform,
            secret_name=IM_SECRET_NAME,
        )
        raw = SecretEnvelopeService(self._secret_keyring).decrypt(gateway.envelope, fields)
        try:
            decoded = json.loads(bytes(raw).decode("utf-8"))
        finally:
            for idx in range(len(raw)):
                raw[idx] = 0
        if not isinstance(decoded, dict):
            raise ValueError("decrypted IM gateway credentials must be a JSON object")
        return decoded

    async def _load_gateway(
        self,
        gateway_id: str,
        *,
        expected_platform: str | None = None,
        require_enabled: bool = True,
    ) -> IMGatewayRecord:
        async with self._database.connect() as conn:
            repo = IMSystemRepository(conn, self._database.dialect)
            gateway = await repo.get_gateway_by_id(gateway_id)
        if gateway is None:
            raise HTTPException(status_code=404, detail="IM gateway not found")
        if expected_platform is not None and gateway.platform != expected_platform:
            raise HTTPException(status_code=404, detail="IM gateway not found")
        if require_enabled and not gateway.enabled:
            raise HTTPException(status_code=404, detail="IM gateway is disabled")
        return gateway

    # ── HTTP Webhook entrypoints ─────────────────────────────────────────────

    async def handle_feishu_webhook(
        self,
        gateway_id: str,
        *,
        headers: Mapping[str, str],
        raw_body: bytes,
    ) -> dict[str, Any]:
        gateway = await self._load_gateway(gateway_id, expected_platform="feishu", require_enabled=False)
        provider = self._providers["feishu"]
        assert isinstance(provider, FeishuProvider)
        creds = self.decrypt_gateway_credentials(gateway)
        try:
            kind, parsed = provider.parse_webhook_request(
                gateway, creds, headers=headers, raw_body=raw_body
            )
        except IMSecurityError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

        if kind == "challenge":
            return dict(parsed)
        if not gateway.enabled:
            return {"code": 0}
        if kind == "message" and isinstance(parsed, InboundMessageEvent):
            await self._dedup_and_schedule_message(gateway, creds, parsed)
        elif kind == "card_action" and isinstance(parsed, CardActionEvent):
            card_resp = await self.handle_card_action(parsed, gateway=gateway, credentials=creds)
            if card_resp is not None:
                return card_resp
        return {"code": 0}

    async def handle_slack_events_webhook(
        self,
        gateway_id: str,
        *,
        headers: Mapping[str, str],
        raw_body: bytes,
        now_seconds: int | None = None,
    ) -> dict[str, Any]:
        gateway = await self._load_gateway(gateway_id, expected_platform="slack", require_enabled=False)
        provider = self._providers["slack"]
        assert isinstance(provider, SlackProvider)
        creds = self.decrypt_gateway_credentials(gateway)
        try:
            kind, parsed = provider.parse_webhook_events(
                gateway,
                creds,
                headers=headers,
                raw_body=raw_body,
                now_seconds=now_seconds,
            )
        except IMSecurityError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

        if kind == "challenge":
            return dict(parsed)
        if not gateway.enabled:
            return {"ok": True}
        if kind == "message" and isinstance(parsed, InboundMessageEvent):
            await self._dedup_and_schedule_message(gateway, creds, parsed)
        return {"ok": True}

    async def handle_slack_interaction_webhook(
        self,
        gateway_id: str,
        *,
        headers: Mapping[str, str],
        raw_body: bytes,
        now_seconds: int | None = None,
    ) -> dict[str, Any]:
        gateway = await self._load_gateway(gateway_id, expected_platform="slack", require_enabled=True)
        provider = self._providers["slack"]
        assert isinstance(provider, SlackProvider)
        creds = self.decrypt_gateway_credentials(gateway)
        try:
            kind, parsed = provider.parse_webhook_interaction(
                gateway,
                creds,
                headers=headers,
                raw_body=raw_body,
                now_seconds=now_seconds,
            )
        except IMSecurityError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

        if kind == "card_action" and isinstance(parsed, CardActionEvent):
            self._spawn(
                self.handle_card_action(parsed, gateway=gateway, credentials=creds),
                tenant_id=gateway.tenant_id,
            )
        return {"ok": True}

    async def verify_wecom_url(
        self,
        gateway_id: str,
        *,
        msg_signature: str | None,
        timestamp: str | None,
        nonce: str | None,
        echostr: str | None,
    ) -> str:
        gateway = await self._load_gateway(gateway_id, expected_platform="wecom", require_enabled=False)
        provider = self._providers["wecom"]
        assert isinstance(provider, WeComProvider)
        creds = self.decrypt_gateway_credentials(gateway)
        try:
            return provider.verify_url_challenge(
                creds,
                msg_signature=msg_signature,
                timestamp=timestamp,
                nonce=nonce,
                echostr=echostr,
            )
        except IMSecurityError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    async def handle_wecom_webhook(
        self,
        gateway_id: str,
        *,
        msg_signature: str | None,
        timestamp: str | None,
        nonce: str | None,
        raw_body: bytes,
    ) -> str:
        gateway = await self._load_gateway(gateway_id, expected_platform="wecom", require_enabled=True)
        provider = self._providers["wecom"]
        assert isinstance(provider, WeComProvider)
        creds = self.decrypt_gateway_credentials(gateway)
        try:
            kind, parsed = provider.parse_webhook_post(
                gateway,
                creds,
                msg_signature=msg_signature,
                timestamp=timestamp,
                nonce=nonce,
                raw_body=raw_body,
            )
        except IMSecurityError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

        if kind == "message" and isinstance(parsed, InboundMessageEvent):
            await self._dedup_and_schedule_message(gateway, creds, parsed)
        elif kind == "card_action" and isinstance(parsed, CardActionEvent):
            self._spawn(
                self.handle_card_action(parsed, gateway=gateway, credentials=creds),
                tenant_id=gateway.tenant_id,
            )
        return "success"

    # ── Deduplication + async dispatch ───────────────────────────────────────

    async def _record_event_if_new(
        self,
        gateway: IMGatewayRecord,
        event: InboundMessageEvent,
    ) -> tuple[bool, str | None]:
        if not event.external_event_id:
            return True, None
        context = TenantContext(tenant_id=gateway.tenant_id, workspace_id=gateway.workspace_id)
        async with TenantUnitOfWork(
            self._database,
            context,
            planning_settings=self._settings.planning,
            workflow_settings=self._settings.workflow,
        ) as uow:
            inserted, row_id = await uow.im.record_inbound_event_if_new(
                gateway_id=gateway.gateway_id,
                external_event_id=event.external_event_id,
                external_message_id=event.external_message_id,
            )
        return inserted, row_id

    async def _dedup_and_schedule_message(
        self,
        gateway: IMGatewayRecord,
        credentials: dict[str, Any],
        event: InboundMessageEvent,
    ) -> None:
        if self._closed:
            return
        inserted, row_id = await self._record_event_if_new(gateway, event)
        if not inserted:
            return
        self._spawn(
            self.process_inbound_message(
                event,
                gateway=gateway,
                credentials=credentials,
                event_row_id=row_id,
                already_deduped=True,
            ),
            tenant_id=gateway.tenant_id,
        )

    async def handle_inbound_message(self, event: InboundMessageEvent) -> None:
        """Long-connection callback: deduplicates and schedules async processing."""
        if self._closed:
            return
        gateway = await self._load_gateway(
            event.gateway_id,
            expected_platform=event.platform,
            require_enabled=True,
        )
        creds = self.decrypt_gateway_credentials(gateway)
        await self._dedup_and_schedule_message(gateway, creds, event)

    async def process_inbound_message(
        self,
        event: InboundMessageEvent,
        *,
        gateway: IMGatewayRecord | None = None,
        credentials: dict[str, Any] | None = None,
        event_row_id: str | None = None,
        already_deduped: bool = False,
    ) -> None:
        if gateway is None:
            gateway = await self._load_gateway(
                event.gateway_id,
                expected_platform=event.platform,
                require_enabled=True,
            )
        if credentials is None:
            credentials = self.decrypt_gateway_credentials(gateway)
        provider = self._providers[gateway.platform]

        if not already_deduped:
            inserted, event_row_id = await self._record_event_if_new(gateway, event)
            if not inserted:
                return

        context = TenantContext(tenant_id=gateway.tenant_id, workspace_id=gateway.workspace_id)
        text = event.text.strip()
        if not text:
            return

        # 1. Explicit pairing flow (/bind <code>)
        if text.lower().startswith("/bind"):
            await self._handle_bind_command(
                gateway=gateway,
                credentials=credentials,
                provider=provider,
                context=context,
                event=event,
                text=text,
            )
            return

        # 2. Enforce strict binding + group isolation
        async with TenantUnitOfWork(
            self._database,
            context,
            planning_settings=self._settings.planning,
            workflow_settings=self._settings.workflow,
        ) as uow:
            user = await uow.users.get_current()
            ws = await uow.workspaces.get_current()
            if user.status != "active" or ws.status != "active":
                return
            binding = await uow.im.get_active_binding(
                gateway_id=gateway.gateway_id,
                external_chat_id=event.external_chat_id,
                external_user_id=event.external_user_id,
            )

        if binding is None:
            if event.chat_scope == "dm":
                await self._safe_send_text(
                    provider,
                    gateway,
                    credentials,
                    event.external_chat_id,
                    "This chat is not bound to MultiClaw yet. Generate a pairing code in MultiClaw -> Automations -> IM Gateways and send `/bind <code>`.",
                )
            return

        if event.chat_scope == "group":
            if not (_is_group_allowed(gateway, event.external_chat_id) and event.mentioned_bot):
                return

        # 3. Slash commands for bound chats
        lowered = text.lower()
        if lowered == "/new" or lowered.startswith("/new "):
            title = text[4:].strip() or f"{gateway.platform.title()} Chat"
            async with TenantUnitOfWork(
                self._database,
                context,
                planning_settings=self._settings.planning,
                workflow_settings=self._settings.workflow,
            ) as uow:
                session = await uow.sessions.create(title[:128])
                await uow.im.set_binding_session(binding.binding_id, session.id)
            await self._safe_send_text(
                provider,
                gateway,
                credentials,
                event.external_chat_id,
                f"Created new session `{session.title}` ({session.id[:8]}).",
            )
            return

        if lowered == "/sessions":
            async with TenantUnitOfWork(
                self._database,
                context,
                planning_settings=self._settings.planning,
                workflow_settings=self._settings.workflow,
                read_only=True,
            ) as uow:
                sessions = await uow.sessions.list(include_archived=False)
            if not sessions:
                await self._safe_send_text(
                    provider,
                    gateway,
                    credentials,
                    event.external_chat_id,
                    "No active sessions. Send `/new` or a message to start one.",
                )
                return
            lines = ["Recent sessions (send `/switch <id_prefix>` to switch):"]
            for s in sessions[:5]:
                marker = "*" if s.id == binding.active_session_id else "-"
                lines.append(f"{marker} `{s.id[:8]}` {s.title}")
            await self._safe_send_text(
                provider, gateway, credentials, event.external_chat_id, "\n".join(lines)
            )
            return

        if lowered.startswith("/switch "):
            target_prefix = text[8:].strip().lower()
            async with TenantUnitOfWork(
                self._database,
                context,
                planning_settings=self._settings.planning,
                workflow_settings=self._settings.workflow,
            ) as uow:
                sessions = await uow.sessions.list(include_archived=False)
                match = next(
                    (s for s in sessions if s.id.lower().startswith(target_prefix)),
                    None,
                )
                if match is not None:
                    await uow.im.set_binding_session(binding.binding_id, match.id)
            if match is None:
                await self._safe_send_text(
                    provider,
                    gateway,
                    credentials,
                    event.external_chat_id,
                    "Session not found.",
                )
            else:
                await self._safe_send_text(
                    provider,
                    gateway,
                    credentials,
                    event.external_chat_id,
                    f"Switched to session `{match.title}` ({match.id[:8]}).",
                )
            return

        if lowered == "/cancel":
            if binding.active_session_id is None:
                await self._safe_send_text(
                    provider, gateway, credentials, event.external_chat_id, "No active session."
                )
                return
            session_ctx = context.for_session(binding.active_session_id)
            active = self._background_runs.active_session(session_ctx)
            await self._background_runs.cancel_session(session_ctx)
            msg = "Cancelled active run." if active else "No running task in current session."
            await self._safe_send_text(provider, gateway, credentials, event.external_chat_id, msg)
            return

        if lowered == "/status":
            status_text = await self._build_status_text(context, binding)
            await self._safe_send_text(
                provider, gateway, credentials, event.external_chat_id, status_text
            )
            return

        if lowered.startswith(("/ok ", "/no ", "/approve ", "/reject ")):
            parts = text.split(None, 1)
            cmd = parts[0].lower()
            code = parts[1].strip() if len(parts) > 1 else ""
            approved = cmd in {"/ok", "/approve"}
            await self._handle_short_code_command(
                gateway=gateway,
                credentials=credentials,
                provider=provider,
                context=context,
                binding=binding,
                code=code,
                approved=approved,
                chat_id=event.external_chat_id,
            )
            return

        # 4. Ensure active session and handle active-run steer vs new run
        binding = await self._ensure_active_session(context, binding, gateway.platform)
        assert binding.active_session_id is not None
        session_id = binding.active_session_id
        session_context = context.for_session(session_id)

        if self._background_runs.session_busy(session_context):
            # If the current run is still in brief setup before BackgroundRunManager.start(), wait briefly.
            for _ in range(25):
                if (
                    self._background_runs.active_session(session_context)
                    or not self._background_runs.session_busy(session_context)
                ):
                    break
                await asyncio.sleep(0.02)

        if self._background_runs.active_session(session_context):
            session_prefix = (context.tenant_id, context.workspace_id, session_id)
            active_run_id = next(
                (rk[3] for rk in self._background_runs._producers if rk[:3] == session_prefix),
                None,
            )
            if active_run_id is None:
                async with self._database.connect() as conn:
                    db_run_id = await conn.scalar(
                        select(agent_runs.c.run_id)
                        .where(
                            agent_runs.c.tenant_id == context.tenant_id,
                            agent_runs.c.workspace_id == context.workspace_id,
                            agent_runs.c.session_id == session_id,
                            agent_runs.c.run_status.in_(("running", "resuming")),
                        )
                        .order_by(agent_runs.c.created_at.desc())
                        .limit(1)
                    )
                    if db_run_id is not None:
                        active_run_id = str(db_run_id)
            if active_run_id is not None:
                try:
                    await self._background_runs.steer(
                        session_context.for_run(session_id, active_run_id),
                        text,
                    )
                    await self._safe_send_text(
                        provider,
                        gateway,
                        credentials,
                        event.external_chat_id,
                        "Added follow-up instruction to current run.",
                    )
                    return
                except HTTPException as exc:
                    if exc.status_code == 429:
                        await self._safe_send_text(
                            provider,
                            gateway,
                            credentials,
                            event.external_chat_id,
                            "Too many follow-up instructions queued for the current run.",
                        )
                        return

        if self._background_runs.session_busy(session_context):
            async def _queued_turn() -> None:
                await self._execute_turn(
                    gateway=gateway,
                    credentials=credentials,
                    provider=provider,
                    context=session_context,
                    binding=binding,
                    event=event,
                    event_row_id=event_row_id,
                    user_input=text,
                )

            try:
                self._background_runs.enqueue(session_context, _queued_turn)
                await self._safe_send_text(
                    provider,
                    gateway,
                    credentials,
                    event.external_chat_id,
                    "Queued your message behind the active task.",
                )
            except HTTPException:
                await self._safe_send_text(
                    provider,
                    gateway,
                    credentials,
                    event.external_chat_id,
                    "Session is busy. Please try again in a moment.",
                )
            return

        await self._execute_turn(
            gateway=gateway,
            credentials=credentials,
            provider=provider,
            context=session_context,
            binding=binding,
            event=event,
            event_row_id=event_row_id,
            user_input=text,
        )

    async def _handle_bind_command(
        self,
        *,
        gateway: IMGatewayRecord,
        credentials: dict[str, Any],
        provider: IMProviderAdapter,
        context: TenantContext,
        event: InboundMessageEvent,
        text: str,
    ) -> None:
        if event.chat_scope == "group" and not _is_group_allowed(gateway, event.external_chat_id):
            return
        parts = text.split(None, 1)
        code = parts[1].strip() if len(parts) > 1 else ""
        if not code:
            await self._safe_send_text(
                provider,
                gateway,
                credentials,
                event.external_chat_id,
                "Usage: `/bind <code>`",
            )
            return

        digest = derive_pairing_code_digest(
            self._auth_signing_key,
            gateway_id=gateway.gateway_id,
            code=code,
        )
        async with TenantUnitOfWork(
            self._database,
            context,
            planning_settings=self._settings.planning,
            workflow_settings=self._settings.workflow,
        ) as uow:
            ok, reason = await uow.im.verify_and_consume_pairing_code(
                gateway_id=gateway.gateway_id,
                candidate_digest=digest,
            )
            if ok:
                await uow.im.upsert_active_binding(
                    gateway_id=gateway.gateway_id,
                    platform=gateway.platform,
                    external_user_id=event.external_user_id,
                    external_chat_id=event.external_chat_id,
                    chat_scope=event.chat_scope,
                    active_session_id=None,
                )
        if ok:
            await self._safe_send_text(
                provider,
                gateway,
                credentials,
                event.external_chat_id,
                "Paired successfully with MultiClaw. Send a message or `/new` to start.",
            )
        elif reason == "locked":
            await self._safe_send_text(
                provider,
                gateway,
                credentials,
                event.external_chat_id,
                "Too many failed pairing attempts. Generate a new pairing code in MultiClaw.",
            )
        elif reason == "expired":
            await self._safe_send_text(
                provider,
                gateway,
                credentials,
                event.external_chat_id,
                "Pairing code expired. Generate a new code in MultiClaw.",
            )
        else:
            await self._safe_send_text(
                provider,
                gateway,
                credentials,
                event.external_chat_id,
                "Invalid pairing code.",
            )

    async def _ensure_active_session(
        self,
        context: TenantContext,
        binding: BindingRecord,
        platform: str,
    ) -> BindingRecord:
        async with TenantUnitOfWork(
            self._database,
            context,
            planning_settings=self._settings.planning,
            workflow_settings=self._settings.workflow,
        ) as uow:
            if binding.active_session_id is not None:
                existing = await uow.sessions.get(binding.active_session_id)
                if existing is not None and existing.status.value == "active":
                    return binding
            created = await uow.sessions.create(f"{platform.title()} Chat")
            updated = await uow.im.set_binding_session(binding.binding_id, created.id)
            assert updated is not None
            return updated

    async def _build_status_text(self, context: TenantContext, binding: BindingRecord) -> str:
        async with TenantUnitOfWork(
            self._database,
            context,
            planning_settings=self._settings.planning,
            workflow_settings=self._settings.workflow,
            read_only=True,
        ) as uow:
            prefs = await uow.preferences.get()
            session = (
                None
                if binding.active_session_id is None
                else await uow.sessions.get(binding.active_session_id)
            )
            pending_count = 0
            if binding.active_session_id is not None:
                pending_count = len(
                    await uow.workflow.list_session_pending_approvals(binding.active_session_id)
                )
        model = (prefs.default_model if prefs else None) or self._settings.llm.default_model
        active_run = (
            False
            if binding.active_session_id is None
            else self._background_runs.active_session(context.for_session(binding.active_session_id))
        )
        session_label = f"{session.title} ({session.id[:8]})" if session else "none"
        run_state = "running" if active_run else "idle"
        return (
            f"Session: {session_label}\n"
            f"Run state: {run_state}\n"
            f"Pending approvals: {pending_count}\n"
            f"Model: {model}"
        )

    # ── Execution & streaming bridge ─────────────────────────────────────────

    async def _execute_turn(
        self,
        *,
        gateway: IMGatewayRecord,
        credentials: dict[str, Any],
        provider: IMProviderAdapter,
        context: TenantContext,
        binding: BindingRecord,
        event: InboundMessageEvent,
        event_row_id: str | None,
        user_input: str,
    ) -> None:
        session_id = str(context.session_id)
        async with self._background_runs.session_admission(context):
            try:
                runtime = await self._runtime_pool.acquire(context)
            except (RuntimeCapacityError, RuntimeUnavailableError):
                await self._safe_send_text(
                    provider,
                    gateway,
                    credentials,
                    event.external_chat_id,
                    "Workspace runtime is busy or temporarily unavailable. Please retry shortly.",
                )
                return

            async with TenantUnitOfWork(
                self._database,
                context,
                planning_settings=self._settings.planning,
                workflow_settings=self._settings.workflow,
            ) as uow:
                prefs = await uow.preferences.get()
                explicit_plan = user_input.lower().startswith("plan:")
                planning_mode = PlanningMode.ALWAYS if explicit_plan else (
                    PlanningMode(prefs.default_planning_mode)
                    if prefs and prefs.default_planning_mode
                    else self._settings.planning.default_mode
                )
                model = (prefs.default_model if prefs and prefs.default_model else None) or self._settings.llm.default_model
                fallback_models = list(prefs.fallback_models) if prefs and prefs.fallback_models else []
                disabled_mcp = set(prefs.disabled_mcp_servers) if prefs and prefs.disabled_mcp_servers else set()
                disabled_skills = set(prefs.disabled_skills) if prefs and prefs.disabled_skills else set()
                custom_instructions = prefs.custom_instructions if prefs else None

            clean_input = user_input[5:].strip() if explicit_plan else user_input
            if not clean_input:
                clean_input = user_input

            # Check Durable Plan routing
            route = PlanningRoute.DIRECT
            if getattr(runtime, "planning_policy", None) is not None and planning_mode is not PlanningMode.NEVER:
                try:
                    decision = await runtime.planning_policy.decide(clean_input, planning_mode)
                    route = decision.mode
                except PlanningUnavailableError:
                    await self._safe_send_text(
                        provider, gateway, credentials, event.external_chat_id, "Planning is disabled."
                    )
                    return
                except Exception:
                    route = PlanningRoute.DIRECT

            if route is PlanningRoute.PLAN and getattr(runtime, "plan_generator", None) is not None:
                await self._start_plan_flow(
                    gateway=gateway,
                    credentials=credentials,
                    provider=provider,
                    context=context,
                    binding=binding,
                    runtime=runtime,
                    clean_input=clean_input,
                    raw_input=user_input,
                    planning_mode=planning_mode,
                    event_row_id=event_row_id,
                    chat_id=event.external_chat_id,
                )
                return

            run_context = context.for_run(session_id, str(uuid4()))
            workflow = WorkflowCoordinator(self._database, settings=self._settings)
            try:
                lease = await workflow.start_run_with_checkpoint(
                    run_context,
                    runtime.runtime_instance_id,
                )
            except TenantRunQuotaError:
                await self._safe_send_text(
                    provider,
                    gateway,
                    credentials,
                    event.external_chat_id,
                    "Concurrent run limit reached. Wait for active runs to finish or send `/cancel`.",
                )
                return

            try:
                runtime_lease = runtime.begin_run()
            except RuntimeError:
                with suppress(Exception):
                    await workflow.finish_run_with_checkpoint(lease, RunStatus.CANCELLED)
                await self._safe_send_text(
                    provider,
                    gateway,
                    credentials,
                    event.external_chat_id,
                    "Runtime unavailable; please try again.",
                )
                return

            handle = RunLeaseHandle(lease)
            reply_message_id: str | None = None
            try:
                reply_message_id = await provider.send_text(
                    gateway,
                    credentials,
                    event.external_chat_id,
                    "Thinking...",
                    reply_to_message_id=event.external_message_id,
                    editable=True,
                )
            except IMProviderError:
                reply_message_id = None

            if event_row_id is not None:
                async with TenantUnitOfWork(
                    self._database,
                    context,
                    planning_settings=self._settings.planning,
                    workflow_settings=self._settings.workflow,
                ) as uow:
                    await uow.im.update_inbound_event_links(
                        event_row_id,
                        session_id=session_id,
                        run_id=str(run_context.run_id),
                        reply_message_id=reply_message_id,
                    )

            accumulated_chunks: list[str] = []
            terminal_error: str | None = None
            awaiting_user = False

            async def _agent_sse_source() -> AsyncIterator[str]:
                nonlocal terminal_error, awaiting_user
                last_edit_ms = 0
                last_edited_len = 0
                interval_ms = self._settings.im.stream_edit_interval_ms
                can_edit = reply_message_id is not None and gateway.platform != "wecom"

                try:
                    async for ev in runtime.agent.handle_message_stream(
                        clean_input,
                        run_context,
                        run_lease_handle=handle,
                        workflow_continuation=runtime.recovery_continuation,
                        model=model,
                        fallback_models=fallback_models,
                        disabled_mcp_servers=disabled_mcp,
                        disabled_skills=disabled_skills,
                        custom_instructions=custom_instructions,
                    ):
                        ev_type = ev.get("type")
                        if ev_type == "token":
                            delta = str(ev.get("content") or "")
                            if delta:
                                accumulated_chunks.append(delta)
                                current = "".join(accumulated_chunks)
                                now_ms = int(time.monotonic() * 1000)
                                if (
                                    can_edit
                                    and reply_message_id is not None
                                    and (
                                        now_ms - last_edit_ms >= interval_ms
                                        or len(current) - last_edited_len >= 300
                                    )
                                ):
                                    if await provider.update_message(
                                        gateway,
                                        credentials,
                                        event.external_chat_id,
                                        reply_message_id,
                                        current,
                                    ):
                                        last_edit_ms = now_ms
                                        last_edited_len = len(current)
                            yield f"data: {json.dumps({'type': 'text-delta', 'delta': delta})}\n\n"
                        elif ev_type == "tool_call":
                            tool_name = str(ev.get("name") or "tool")
                            if can_edit and reply_message_id is not None and not accumulated_chunks:
                                now_ms = int(time.monotonic() * 1000)
                                if now_ms - last_edit_ms >= interval_ms:
                                    if await provider.update_message(
                                        gateway,
                                        credentials,
                                        event.external_chat_id,
                                        reply_message_id,
                                        f"Running `{tool_name}`...",
                                    ):
                                        last_edit_ms = now_ms
                        elif ev_type == "done":
                            data = ev.get("data") or {}
                            if data.get("state") == ContinuationState.AWAITING_USER.value:
                                awaiting_user = True
                            else:
                                done_content = str(ev.get("content") or "")
                                if done_content and not accumulated_chunks:
                                    accumulated_chunks.append(done_content)
                        elif ev_type == "error":
                            terminal_error = str(ev.get("content") or "Execution failed")
                except Exception as exc:
                    terminal_error = public_error_message(exc)
                    with suppress(Exception):
                        await handle.refresh(
                            lambda current_lease: workflow.finish_run_with_checkpoint(
                                current_lease, RunStatus.FAILED_TERMINAL
                            )
                        )
                finally:
                    if not awaiting_user and not terminal_error:
                        with suppress(Exception):
                            persisted = await workflow.get_run(run_context)
                            if persisted is not None and persisted.status is RunStatus.RUNNING:
                                await handle.refresh(
                                    lambda current_lease: workflow.finish_run_with_checkpoint(
                                        current_lease, RunStatus.COMPLETED
                                    )
                                )
                    runtime_lease.close()
                yield "data: [DONE]\n\n"

            await self._background_runs.start(
                run_context,
                _agent_sse_source(),
                workspace_root=getattr(runtime, "workspace_root", None),
            )
            async for _ in self._background_runs.events(run_context):
                pass

            if awaiting_user:
                if reply_message_id is not None and gateway.platform != "wecom":
                    with suppress(Exception):
                        await provider.update_message(
                            gateway,
                            credentials,
                            event.external_chat_id,
                            reply_message_id,
                            "Waiting for your approval below...",
                        )
                await self._send_pending_approvals_for_run(
                    gateway=gateway,
                    credentials=credentials,
                    provider=provider,
                    binding=binding,
                    run_context=run_context,
                )
                return

            final_text = terminal_error or "".join(accumulated_chunks).strip() or "Done."
            await self._deliver_final_text(
                provider=provider,
                gateway=gateway,
                credentials=credentials,
                chat_id=event.external_chat_id,
                reply_message_id=reply_message_id,
                text=final_text,
            )

    async def _start_plan_flow(
        self,
        *,
        gateway: IMGatewayRecord,
        credentials: dict[str, Any],
        provider: IMProviderAdapter,
        context: TenantContext,
        binding: BindingRecord,
        runtime: Any,
        clean_input: str,
        raw_input: str,
        planning_mode: PlanningMode,
        event_row_id: str | None,
        chat_id: str,
    ) -> None:
        session_id = str(context.session_id)
        async with TenantUnitOfWork(
            self._database,
            context,
            planning_settings=self._settings.planning,
            workflow_settings=self._settings.workflow,
            read_only=True,
        ) as uow:
            recent_msgs = await uow.memory.recent(limit=500, entry_type="chat_message")
            user_turn_index = max((m.turn_index for m in recent_msgs), default=0) + 1
        async with TenantUnitOfWork(
            self._database,
            context,
            planning_settings=self._settings.planning,
            workflow_settings=self._settings.workflow,
        ) as write_uow:
            user_entry = await write_uow.memory.save(
                MemoryEntry(
                    content=raw_input,
                    type="chat_message",
                    role="user",
                    session_id=session_id,
                    turn_index=user_turn_index,
                )
            )

        run_context = context.for_run(session_id, str(uuid4()))
        generated = await runtime.plan_generator.generate(
            clean_input,
            max_steps=self._settings.planning.max_steps,
            max_depth=self._settings.planning.max_dependency_depth,
            max_attempts=self._settings.planning.max_step_attempts,
        )
        draft = PlanningService._draft(generated)
        service = PlanningService(
            self._database,
            settings=self._settings,
            generator=runtime.plan_generator,
        )
        trigger_mode = (
            PlanTriggerMode.EXPLICIT
            if planning_mode is PlanningMode.ALWAYS
            else PlanTriggerMode.AUTOMATIC
        )
        materialized = await service.materialize_initial(
            MaterializeInitialPlan(
                context=run_context,
                runtime_instance_id=runtime.runtime_instance_id,
                source_message_id=user_entry.id,
                trigger_mode=trigger_mode,
                draft=draft,
                assistant_turn_index=user_turn_index + 1,
            )
        )
        if event_row_id is not None:
            async with TenantUnitOfWork(
                self._database,
                context,
                planning_settings=self._settings.planning,
                workflow_settings=self._settings.workflow,
            ) as uow:
                await uow.im.update_inbound_event_links(
                    event_row_id,
                    session_id=session_id,
                    run_id=str(run_context.run_id),
                )

        steps_md = "\n".join(
            f"{step.ordinal}. {step.title}"
            for step in materialized.plan.current.steps[:10]
        )
        body = f"Objective: {materialized.plan.current.objective}\n\n{steps_md}"
        short_code = _generate_short_code()
        async with TenantUnitOfWork(
            self._database,
            context,
            planning_settings=self._settings.planning,
            workflow_settings=self._settings.workflow,
        ) as uow:
            await uow.im.create_short_approval(
                gateway_id=gateway.gateway_id,
                binding_id=binding.binding_id,
                short_code=short_code,
                target_kind="plan",
                target_id=materialized.plan.plan_id,
                target_version=materialized.plan.current_version,
                session_id=session_id,
                run_id=str(run_context.run_id),
                ttl_ms=self._settings.im.approval_card_ttl_seconds * 1000,
            )
        await provider.send_approval_card(
            gateway,
            credentials,
            chat_id,
            title=f"Plan Review v{materialized.plan.current_version}",
            body=body,
            target_kind="plan",
            target_id=materialized.plan.plan_id,
            version=materialized.plan.current_version,
            short_code=short_code,
        )

    async def _send_pending_approvals_for_run(
        self,
        *,
        gateway: IMGatewayRecord,
        credentials: dict[str, Any],
        provider: IMProviderAdapter,
        binding: BindingRecord,
        run_context: TenantContext,
        seen_ids: set[str] | None = None,
    ) -> set[str]:
        sent = set(seen_ids or ())
        async with self._database.connect() as conn:
            rows = (
                await conn.execute(
                    select(approval_requests)
                    .where(
                        approval_requests.c.tenant_id == run_context.tenant_id,
                        approval_requests.c.workspace_id == run_context.workspace_id,
                        approval_requests.c.session_id == run_context.session_id,
                        approval_requests.c.run_id == run_context.run_id,
                        approval_requests.c.approval_status == ApprovalStatus.AWAITING_USER.value,
                    )
                    .order_by(approval_requests.c.requested_at.asc())
                )
            ).mappings().all()
            wf_repo = WorkflowRepository(
                conn,
                self._database.dialect,
                self._settings.workflow.heartbeat_ms,
                self._settings.workflow.lease_ttl_ms,
            )
            details: list[tuple[str, int, str, str]] = []
            for row in rows:
                aid = str(row["approval_id"])
                if aid in sent:
                    continue
                execution = await wf_repo.get_execution_by_approval_id(run_context, aid)
                tool_name = execution.tool_name if execution else "tool"
                args_preview = str(redact(execution.input_payload_json if execution else "{}"))[:400]
                details.append((aid, int(row["version"]), tool_name, args_preview))

        for aid, version, tool_name, args_preview in details:
            short_code = _generate_short_code()
            async with TenantUnitOfWork(
                self._database,
                run_context,
                planning_settings=self._settings.planning,
                workflow_settings=self._settings.workflow,
            ) as uow:
                await uow.im.create_short_approval(
                    gateway_id=gateway.gateway_id,
                    binding_id=binding.binding_id,
                    short_code=short_code,
                    target_kind="approval",
                    target_id=aid,
                    target_version=version,
                    session_id=str(run_context.session_id),
                    run_id=str(run_context.run_id),
                    ttl_ms=self._settings.im.approval_card_ttl_seconds * 1000,
                )
            await provider.send_approval_card(
                gateway,
                credentials,
                binding.external_chat_id,
                title=f"Tool Approval: {tool_name}",
                body=f"Tool: `{tool_name}`\nArguments:\n```\n{args_preview}\n```",
                target_kind="approval",
                target_id=aid,
                version=version,
                short_code=short_code,
            )
            sent.add(aid)
        return sent

    # ── Interactive Card / Short-Code Decisions ──────────────────────────────

    async def _handle_short_code_command(
        self,
        *,
        gateway: IMGatewayRecord,
        credentials: dict[str, Any],
        provider: IMProviderAdapter,
        context: TenantContext,
        binding: BindingRecord,
        code: str,
        approved: bool,
        chat_id: str,
    ) -> None:
        if not code:
            await self._safe_send_text(
                provider, gateway, credentials, chat_id, "Usage: `/ok <code>` or `/no <code>`"
            )
            return
        async with TenantUnitOfWork(
            self._database,
            context,
            planning_settings=self._settings.planning,
            workflow_settings=self._settings.workflow,
        ) as uow:
            challenge = await uow.im.resolve_short_approval(
                binding_id=binding.binding_id,
                short_code=code,
            )
        if challenge is None:
            await self._safe_send_text(
                provider,
                gateway,
                credentials,
                chat_id,
                "Invalid or expired approval code.",
            )
            return

        decision = (
            ("approve_plan" if approved else "reject_plan")
            if challenge.target_kind == "plan"
            else ("approve_once" if approved else "reject")
        )
        await self._apply_decision(
            gateway=gateway,
            credentials=credentials,
            provider=provider,
            binding=binding,
            action_kind=challenge.target_kind,
            decision=decision,
            target_id=challenge.target_id,
            version=challenge.target_version,
            card_message_id=None,
        )

    async def handle_card_action(
        self,
        event: CardActionEvent,
        *,
        gateway: IMGatewayRecord | None = None,
        credentials: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        if gateway is None:
            gateway = await self._load_gateway(
                event.gateway_id,
                expected_platform=event.platform,
                require_enabled=True,
            )
        if credentials is None:
            credentials = self.decrypt_gateway_credentials(gateway)
        provider = self._providers[gateway.platform]
        context = TenantContext(tenant_id=gateway.tenant_id, workspace_id=gateway.workspace_id)

        async with TenantUnitOfWork(
            self._database,
            context,
            planning_settings=self._settings.planning,
            workflow_settings=self._settings.workflow,
        ) as uow:
            binding = await uow.im.get_active_binding(
                gateway_id=gateway.gateway_id,
                external_chat_id=event.external_chat_id,
                external_user_id=event.external_user_id,
            )
            if binding is None and event.external_user_id == event.external_chat_id:
                binding = await uow.im.get_active_binding(
                    gateway_id=gateway.gateway_id,
                    external_chat_id=event.external_chat_id,
                    external_user_id=event.external_user_id,
                )

        if binding is None or binding.tenant_id != gateway.tenant_id:
            if gateway.platform == "feishu":
                return {"toast": {"type": "error", "content": "Unauthorized user"}}
            return None

        title, summary = await self._apply_decision(
            gateway=gateway,
            credentials=credentials,
            provider=provider,
            binding=binding,
            action_kind=event.action_kind,
            decision=event.decision,
            target_id=event.target_id,
            version=event.version,
            card_message_id=event.external_message_id,
        )
        if gateway.platform == "feishu":
            return {
                "toast": {"type": "info", "content": title},
                "card": {
                    "type": "raw",
                    "data": build_feishu_markdown_card(
                        content=summary,
                        title=title,
                        template="grey",
                    ),
                },
            }
        return None

    async def _apply_decision(
        self,
        *,
        gateway: IMGatewayRecord,
        credentials: dict[str, Any],
        provider: IMProviderAdapter,
        binding: BindingRecord,
        action_kind: str,
        decision: str,
        target_id: str,
        version: int,
        card_message_id: str | None,
    ) -> tuple[str, str]:
        base_context = TenantContext(tenant_id=gateway.tenant_id, workspace_id=gateway.workspace_id)
        if action_kind == "heartbeat":
            return await self._apply_heartbeat_card_decision(
                gateway=gateway,
                credentials=credentials,
                provider=provider,
                binding=binding,
                base_context=base_context,
                decision=decision,
                alert_id=target_id,
                card_message_id=card_message_id,
            )
        if action_kind == "plan":
            approved = decision == "approve_plan"
            plan_action = PlanDecisionAction.APPROVE if approved else PlanDecisionAction.REJECT
            try:
                async with self._database.connect() as conn:
                    plan_ctx = await PlanRepository.locate_context(
                        conn,
                        tenant_id=gateway.tenant_id,
                        plan_id=target_id,
                    )
                    if plan_ctx.workspace_id != gateway.workspace_id:
                        raise PlanNotFoundError("Plan not found")
                    plan_repo = PlanRepository(
                        conn,
                        self._database.dialect,
                        plan_ctx,
                        self._settings.planning,
                    )
                    snapshot = await plan_repo.get(target_id)
                if snapshot is None:
                    raise PlanNotFoundError("Plan not found")
                if snapshot.current_version != version:
                    raise PlanVersionConflictError(snapshot)

                runtime = await self._runtime_pool.acquire(plan_ctx)
                service = PlanningService(
                    self._database,
                    settings=self._settings,
                    generator=getattr(runtime, "plan_generator", None),
                )
                result = await service.decide(
                    PlanDecisionRequest(
                        decision_id=f"im-{gateway.gateway_id}-{target_id}-{version}-{decision}",
                        plan_id=target_id,
                        plan_version=snapshot.current_version,
                        expected_version=snapshot.aggregate_version,
                        action=plan_action,
                    ),
                    decided_by=gateway.tenant_id,
                    runtime_instance_id=runtime.runtime_instance_id,
                )
            except (PlanNotFoundError, PlanVersionConflictError, InvalidTransitionError, VersionConflictError):
                title = "Plan Decision Failed"
                summary = "Plan was already decided or superseded."
                await self._finalize_card_or_notify(
                    provider, gateway, credentials, binding, card_message_id, title, summary
                )
                return title, summary

            title = "Plan Approved" if approved else "Plan Rejected"
            summary = f"{title}: {result.snapshot.current.objective}"
            await self._finalize_card_or_notify(
                provider, gateway, credentials, binding, card_message_id, title, summary
            )
            if approved and result.lease is not None:
                handle = RunLeaseHandle(result.lease)
                runtime_lease = runtime.begin_run()
                plan_execution = getattr(runtime, "plan_execution", None)
                if plan_execution is None:
                    from multiclaw.planner.execution import PlanExecutionCoordinator

                    plan_execution = PlanExecutionCoordinator(
                        self._database,
                        settings=self._settings,
                        event_router=getattr(runtime, "event_router", None),
                    )

                async def _plan_sse_source() -> AsyncIterator[str]:
                    try:
                        await plan_execution.execute_with_final_summary(
                            context=result.run.context,
                            run_lease_handle=handle,
                            runner=runtime.agent,
                        )
                    except Exception as exc:
                        logger.warning(
                            "IM plan execution failed error_type=%s", type(exc).__name__
                        )
                    finally:
                        runtime_lease.close()
                    yield "data: [DONE]\n\n"

                await self._background_runs.start(
                    result.run.context,
                    _plan_sse_source(),
                    workspace_root=getattr(runtime, "workspace_root", None),
                )
                self._spawn(
                    self._watch_run_until_pause_or_finish(
                        gateway=gateway,
                        credentials=credentials,
                        provider=provider,
                        binding=binding,
                        run_context=result.run.context,
                    ),
                    tenant_id=gateway.tenant_id,
                )
            return title, summary

        # Tool approval decision
        approved = decision in {"approve_once", "approve_session"}
        async with self._database.connect() as conn:
            wf_repo = WorkflowRepository(
                conn,
                self._database.dialect,
                self._settings.workflow.heartbeat_ms,
                self._settings.workflow.lease_ttl_ms,
            )
            approval = await wf_repo.get_workspace_approval(
                base_context.tenant_id,
                base_context.workspace_id,
                target_id,
            )
            execution = (
                None
                if approval is None
                else await wf_repo.get_execution_by_approval_id(approval.context, target_id)
            )
        if approval is None:
            title = "Approval Unavailable"
            summary = "Approval request not found."
            await self._finalize_card_or_notify(
                provider, gateway, credentials, binding, card_message_id, title, summary
            )
            return title, summary

        coordinator = WorkflowCoordinator(self._database, settings=self._settings)
        try:
            await coordinator.decide_approval(
                approval.context,
                target_id,
                approved=approved,
                version=version,
            )
        except (InvalidTransitionError, VersionConflictError):
            title = "Approval Already Resolved"
            summary = "This approval request was already processed or expired."
            await self._finalize_card_or_notify(
                provider, gateway, credentials, binding, card_message_id, title, summary
            )
            return title, summary

        if decision == "approve_session" and execution is not None:
            async with TenantUnitOfWork(
                self._database,
                approval.context,
                planning_settings=self._settings.planning,
                workflow_settings=self._settings.workflow,
            ) as uow:
                await uow.permission_rules.create_rule(
                    tool_name=execution.tool_name,
                    pattern=_build_remember_pattern(
                        execution.tool_name, execution.input_payload_json
                    ),
                    effect="allow",
                    session_id=str(approval.context.session_id),
                )

        title = "Approved" if approved else "Rejected"
        tool_label = execution.tool_name if execution else "tool"
        summary = f"{title} `{tool_label}`."
        await self._finalize_card_or_notify(
            provider, gateway, credentials, binding, card_message_id, title, summary
        )
        if self._recovery_worker is not None:
            with suppress(Exception):
                await self._recovery_worker.recover_once()
        self._spawn(
            self._watch_run_until_pause_or_finish(
                gateway=gateway,
                credentials=credentials,
                provider=provider,
                binding=binding,
                run_context=approval.context,
                already_seen_approvals={target_id},
            ),
            tenant_id=gateway.tenant_id,
        )
        return title, summary

    async def _apply_heartbeat_card_decision(
        self,
        *,
        gateway: IMGatewayRecord,
        credentials: dict[str, Any],
        provider: IMProviderAdapter,
        binding: BindingRecord,
        base_context: TenantContext,
        decision: str,
        alert_id: str,
        card_message_id: str | None,
    ) -> tuple[str, str]:
        from multiclaw.automations.runner import execute_automated_prompt
        from multiclaw.memory.distiller import resolve_matching_memories

        async with TenantUnitOfWork(
            self._database,
            base_context,
            planning_settings=self._settings.planning,
            workflow_settings=self._settings.workflow,
        ) as uow:
            alert = await uow.heartbeat.get_alert(alert_id)
            if alert is None:
                title = "Alert Unavailable"
                summary = "Proactive alert not found."
                await self._finalize_card_or_notify(
                    provider, gateway, credentials, binding, card_message_id, title, summary
                )
                return title, summary

            if decision == "dismiss":
                await uow.heartbeat.update_alert_status(alert_id, status="dismissed")
                mem_ids = alert.evidence.get("memory_ids")
                resolved_ids: list[str] = []
                if isinstance(mem_ids, list):
                    resolved_ids = [str(m) for m in mem_ids if isinstance(m, str) and m.strip()]
                elif isinstance(alert.evidence.get("memory_id"), str):
                    resolved_ids = [str(alert.evidence["memory_id"])]
                if resolved_ids:
                    await resolve_matching_memories(uow, entry_ids=resolved_ids)
                title = "Marked Resolved"
                summary = f"Resolved: {alert.title}"
            elif decision == "mute":
                await uow.heartbeat.update_alert_status(alert_id, status="dismissed")
                watch_id = alert.evidence.get("watch_id")
                if isinstance(watch_id, str) and watch_id.strip():
                    await uow.heartbeat.update_watch(
                        watch_id.strip(),
                        enabled=False,
                        next_check_at_ms=None,
                        update_next_check=True,
                    )
                title = "Muted Alert"
                summary = f"Muted future updates for: {alert.title}"
            elif decision == "act":
                session_id: str | None = binding.active_session_id
                if session_id is not None:
                    existing_session = await uow.sessions.get(session_id)
                    if existing_session is None or existing_session.status.value != "active":
                        session_id = None
                if session_id is None:
                    created_session = await uow.sessions.create(f"{gateway.platform.title()} Chat")
                    updated_binding = await uow.im.set_binding_session(
                        binding.binding_id, created_session.id
                    )
                    assert updated_binding is not None
                    session_id = updated_binding.active_session_id
                await uow.heartbeat.update_alert_status(
                    alert_id,
                    status="acted",
                    session_id=session_id,
                )
                title = "Handling Alert"
                summary = f"Started deep follow-up for: {alert.title}"
                prompt = alert.suggested_prompt or f"{alert.title}\n\n{alert.summary}"

                async def _run_followup() -> None:
                    outcome = await execute_automated_prompt(
                        database=self._database,
                        settings=self._settings,
                        runtime_pool=self._runtime_pool,
                        context=base_context,
                        prompt=prompt,
                        title=f"Heartbeat: {alert.title[:80]}",
                        preferred_session_id=session_id,
                    )
                    if outcome.summary:
                        await self._safe_send_text(
                            provider,
                            gateway,
                            credentials,
                            binding.external_chat_id,
                            f"[{alert.title}]\n{outcome.summary}",
                        )

                self._spawn(_run_followup(), tenant_id=gateway.tenant_id)
            else:
                title = "Unknown Action"
                summary = f"Unsupported heartbeat action: {decision}"

        await self._finalize_card_or_notify(
            provider, gateway, credentials, binding, card_message_id, title, summary
        )
        return title, summary

    async def _finalize_card_or_notify(
        self,
        provider: IMProviderAdapter,
        gateway: IMGatewayRecord,
        credentials: dict[str, Any],
        binding: BindingRecord,
        card_message_id: str | None,
        title: str,
        summary: str,
    ) -> None:
        updated = False
        if card_message_id:
            with suppress(Exception):
                updated = await provider.resolve_card(
                    gateway,
                    credentials,
                    binding.external_chat_id,
                    card_message_id,
                    title=title,
                    summary=summary,
                )
        if not updated:
            await self._safe_send_text(
                provider, gateway, credentials, binding.external_chat_id, f"[{title}] {summary}"
            )

    async def _watch_run_until_pause_or_finish(
        self,
        *,
        gateway: IMGatewayRecord,
        credentials: dict[str, Any],
        provider: IMProviderAdapter,
        binding: BindingRecord,
        run_context: TenantContext,
        already_seen_approvals: set[str] | None = None,
    ) -> None:
        seen_approvals = set(already_seen_approvals or ())
        deadline = time.monotonic() + float(self._settings.runtime.max_run_seconds)
        while not self._closed and time.monotonic() < deadline:
            async with self._database.connect() as conn:
                wf_repo = WorkflowRepository(
                    conn,
                    self._database.dialect,
                    self._settings.workflow.heartbeat_ms,
                    self._settings.workflow.lease_ttl_ms,
                )
                run = await wf_repo.get_run(run_context)
            if run is None:
                return
            if run.status is RunStatus.AWAITING_USER:
                new_seen = await self._send_pending_approvals_for_run(
                    gateway=gateway,
                    credentials=credentials,
                    provider=provider,
                    binding=binding,
                    run_context=run_context,
                    seen_ids=seen_approvals,
                )
                if new_seen != seen_approvals:
                    return
            elif run.status in TERMINAL_RUN_STATUSES:
                text = await self._read_latest_assistant_reply(run_context, run.status)
                await self._safe_send_text(
                    provider, gateway, credentials, binding.external_chat_id, text
                )
                return
            await asyncio.sleep(0.25)

    async def _read_latest_assistant_reply(
        self,
        context: TenantContext,
        status: RunStatus,
    ) -> str:
        async with TenantUnitOfWork(
            self._database,
            context,
            planning_settings=self._settings.planning,
            workflow_settings=self._settings.workflow,
            read_only=True,
        ) as uow:
            entries = await uow.memory.recent(20, entry_type="chat_message")
        for entry in entries:
            if entry.role == "assistant" and entry.content.strip():
                return entry.content.strip()
        if status is RunStatus.COMPLETED:
            return "Task completed."
        return f"Task finished with status: {status.value}."

    async def _deliver_final_text(
        self,
        *,
        provider: IMProviderAdapter,
        gateway: IMGatewayRecord,
        credentials: dict[str, Any],
        chat_id: str,
        reply_message_id: str | None,
        text: str,
    ) -> None:
        sanitized = sanitize_im_text(text, limit=3800) or "Done."
        if reply_message_id is not None and gateway.platform != "wecom":
            updated = False
            with suppress(Exception):
                updated = await provider.update_message(
                    gateway, credentials, chat_id, reply_message_id, sanitized
                )
            if updated:
                return
        await self._safe_send_text(provider, gateway, credentials, chat_id, sanitized)

    async def _safe_send_text(
        self,
        provider: IMProviderAdapter,
        gateway: IMGatewayRecord,
        credentials: dict[str, Any],
        chat_id: str,
        text: str,
    ) -> None:
        with suppress(Exception):
            await provider.send_text(gateway, credentials, chat_id, text)
