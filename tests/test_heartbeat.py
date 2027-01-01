from __future__ import annotations

import asyncio
import base64
import json
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import jwt
import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import func, insert, select

from multiclaw.cli import alembic_config
from multiclaw.config import HeartbeatSettings, Settings
from multiclaw.heartbeat.collectors.memory_signals import collect_memory_signals
from multiclaw.heartbeat.collectors.web_watch import collect_web_watch_signals
from multiclaw.heartbeat.collectors.workspace_diff import collect_workspace_diff_signals
from multiclaw.heartbeat.dispatcher import ProactiveDispatcher
from multiclaw.heartbeat.repository import utc_day_key
from multiclaw.heartbeat.triage import (
    execute_heartbeat_cycle,
    is_within_quiet_hours,
    morning_brief_slot_info,
    validate_quiet_hours,
)
from multiclaw.heartbeat.worker import HeartbeatWorker
from multiclaw.im.dispatcher import IMDispatcher
from multiclaw.im.models import CardActionEvent, InboundMessageEvent
from multiclaw.im.providers.feishu import build_feishu_proactive_card
from multiclaw.im.providers.slack import build_slack_proactive_blocks
from multiclaw.im.providers.wecom import build_wecom_proactive_card
from multiclaw.memory.distiller import (
    distill_and_save_memories,
    extract_due_at_ms,
    extract_memory_candidates,
)
from multiclaw.memory.models import MemoryEntry
from multiclaw.mobile.push import MobilePushService
from multiclaw.runtime.inference import record_tenant_usage
from multiclaw.storage import Database
from multiclaw.storage.schema import (
    heartbeat_alerts,
    heartbeat_configs,
    heartbeat_usage_daily,
    heartbeat_watches,
)
from multiclaw.storage.uow import AuthUnitOfWork, DeletionUnitOfWork, TenantUnitOfWork
from multiclaw.tenancy import TenantContext


def _keyring_b64() -> str:
    payload = {"active_key_version": 1, "keys": {"1": base64.b64encode(b"h" * 32).decode("ascii")}}
    return base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")


def _configure_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    heartbeat_enabled: bool = True,
    im_enabled: bool = False,
) -> tuple[str, Path]:
    db_path = tmp_path / "heartbeat-test.db"
    database_url = f"sqlite+aiosqlite:///{db_path}"
    ws_root = tmp_path / "workspaces"
    ws_root.mkdir(parents=True, exist_ok=True)
    command.upgrade(alembic_config(database_url=database_url), "head")

    monkeypatch.setenv("MULTICLAW_DATABASE__DRIVER", "sqlite")
    monkeypatch.setenv("MULTICLAW_DATABASE__URL", database_url)
    monkeypatch.setenv("MULTICLAW_WORKSPACE__ROOT", str(ws_root))
    monkeypatch.setenv("MULTICLAW_HEARTBEAT__ENABLED", "true" if heartbeat_enabled else "false")
    monkeypatch.setenv("MULTICLAW_IM__ENABLED", "true" if im_enabled else "false")
    monkeypatch.setenv("MULTICLAW_MCP__ENABLED", "false")
    monkeypatch.setenv("MULTICLAW_SKILL__ENABLED", "false")
    monkeypatch.setenv("MULTICLAW_BREVO__MOCK", "true")
    monkeypatch.setenv("MULTICLAW_RESEND__MOCK", "true")
    monkeypatch.setenv("MULTICLAW_SECRETS__ALLOW_PLATFORM_FALLBACK", "false")
    monkeypatch.setenv("MULTICLAW_AUTH_JWT_SIGNING_KEY", "test-heartbeat-signing-key-32bytes!!")
    monkeypatch.setenv("MULTICLAW_SECRETS_KEYRING_B64", _keyring_b64())
    return database_url, ws_root


def _seed_session_headers(
    app, client: TestClient, email: str
) -> tuple[dict[str, str], TenantContext]:
    client.cookies.clear()
    csrf_resp = client.get("/api/auth/csrf")
    assert csrf_resp.status_code == 200
    csrf = csrf_resp.cookies["csrf_token"]
    database: Database = app.state.database

    async def _seed_user():
        async with AuthUnitOfWork(database) as uow:
            return await uow.users.create_user_with_default_workspace(email=email)

    assert client.portal is not None
    user = client.portal.call(_seed_user)
    workspace_id = str(user.default_workspace_id)
    now_s = int(time.time())
    token = jwt.encode(
        {
            "sub": user.id,
            "email": user.email,
            "auth_epoch": user.auth_epoch,
            "aud": "multiclaw-api",
            "iat": now_s,
            "exp": now_s + 3600,
        },
        app.state.auth.signing_key,
        algorithm="HS256",
    )
    client.cookies.set("token", token)
    headers = {"X-CSRF-Token": csrf, "Origin": "http://testserver"}
    return headers, TenantContext(tenant_id=user.id, workspace_id=workspace_id)


async def _init_db_and_tenant(tmp_path: Path) -> tuple[Database, Settings, TenantContext]:
    db_path = tmp_path / "unit.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"
    await asyncio.to_thread(command.upgrade, alembic_config(database_url=db_url), "head")
    settings = Settings(
        _config_file="/nonexistent",
        database={"driver": "sqlite", "url": db_url},
        workspace={"root": str(tmp_path / "workspaces")},
        heartbeat={"enabled": True, "default_cooldown_minutes": 120},
        secrets={"allow_platform_fallback": False},
    )
    database = Database.create(settings.database)
    async with AuthUnitOfWork(database) as auth_uow:
        user = await auth_uow.users.create_user_with_default_workspace("unit@example.com")
    assert user.default_workspace_id is not None
    return database, settings, TenantContext(user.id, str(user.default_workspace_id))


# ── 1. Config, Capabilities & Deletion Purge ────────────────────────────────


def test_heartbeat_settings_toml_and_env_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    defaults = HeartbeatSettings()
    assert defaults.enabled is False
    assert defaults.poll_interval_seconds == 30.0
    assert defaults.max_triage_tokens_per_run == 4000
    assert defaults.default_daily_token_budget == 30000
    assert defaults.default_cooldown_minutes == 360
    assert defaults.max_watches_per_tenant == 10
    assert defaults.min_watch_interval_minutes == 30

    cfg_path = tmp_path / "hb.toml"
    cfg_path.write_text(
        """
[heartbeat]
enabled = true
poll_interval_seconds = 15
triage_model = "gpt-4o-mini"
max_watches_per_tenant = 4
min_watch_interval_minutes = 45
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("MULTICLAW_HEARTBEAT__DEFAULT_DAILY_TOKEN_BUDGET", "12000")
    loaded = Settings(_config_file=str(cfg_path))
    assert loaded.heartbeat.enabled is True
    assert loaded.heartbeat.poll_interval_seconds == 15.0
    assert loaded.heartbeat.triage_model == "gpt-4o-mini"
    assert loaded.heartbeat.max_watches_per_tenant == 4
    assert loaded.heartbeat.min_watch_interval_minutes == 45
    assert loaded.heartbeat.default_daily_token_budget == 12000


@pytest.mark.asyncio
async def test_purge_account_removes_all_heartbeat_rows(tmp_path: Path) -> None:
    database, settings, ctx = await _init_db_and_tenant(tmp_path)
    now_ms = int(time.time() * 1000)
    try:
        async with TenantUnitOfWork(
            database, ctx, planning_settings=settings.planning, workflow_settings=settings.workflow
        ) as uow:
            await uow.heartbeat.get_or_create_config()
            await uow.heartbeat.create_watch(
                name="Release Watch",
                watch_type="url",
                target="https://example.com/releases",
                criteria="new release",
                interval_minutes=60,
                next_check_at_ms=now_ms,
            )
            sess = await uow.sessions.create(title="Follow-up")
            await uow.heartbeat.create_alert(
                category="watch_update",
                dedupe_key="watch:1",
                title="Release v2",
                summary="New release detected.",
                session_id=sess.id,
            )
            await uow.heartbeat.add_daily_usage(tokens_delta=100, notifications_delta=1, day_utc=utc_day_key(now_ms))

        async with database.write_transaction() as conn:
            from sqlalchemy import update as sa_update
            from multiclaw.storage.schema import deletion_jobs as tbl_del_jobs, users as tbl_users

            await conn.execute(
                sa_update(tbl_users)
                .where(tbl_users.c.id == ctx.tenant_id)
                .values(status="pending_purge")
            )
            await conn.execute(
                insert(tbl_del_jobs).values(
                    job_id=str(uuid4()),
                    tenant_id=ctx.tenant_id,
                    status="scheduled",
                    purge_after=now_ms - 1000,
                    requested_at=now_ms - 2000,
                    started_at=None,
                    worker_id=None,
                    lease_expires_at=None,
                    heartbeat_at=None,
                    fencing_token=0,
                    version=1,
                    attempt_count=0,
                    last_error=None,
                )
            )

        async with DeletionUnitOfWork(database, ctx.tenant_id) as duow:
            claimed = await duow.deletions.claim_due(worker_id="w1", lease_ttl_ms=5000)
        assert claimed is not None

        async with DeletionUnitOfWork(database, ctx.tenant_id) as duow:
            purged = await duow.deletions.purge_account(
                ctx.tenant_id,
                worker_id="w1",
                fencing_token=claimed.fencing_token,
                version=claimed.version,
            )
        assert purged is True

        async with database.connect() as conn:
            for tbl in (heartbeat_alerts, heartbeat_watches, heartbeat_usage_daily, heartbeat_configs):
                cnt = await conn.scalar(
                    select(func.count()).select_from(tbl).where(tbl.c.tenant_id == ctx.tenant_id)
                )
                assert cnt == 0
    finally:
        await database.dispose()


@pytest.mark.asyncio
async def test_cas_claim_prevents_duplicate_worker_execution(tmp_path: Path) -> None:
    database, settings, ctx = await _init_db_and_tenant(tmp_path)
    try:
        async with TenantUnitOfWork(
            database, ctx, planning_settings=settings.planning, workflow_settings=settings.workflow
        ) as uow:
            cfg = await uow.heartbeat.upsert_config(enabled=True, next_check_at_ms=1000, update_next_check=True)

        async with TenantUnitOfWork(
            database, ctx, planning_settings=settings.planning, workflow_settings=settings.workflow
        ) as uow:
            first = await uow.heartbeat.claim_due_config(
                expected_version=cfg.version,
                next_check_at_ms=999_999,
            )
        async with TenantUnitOfWork(
            database, ctx, planning_settings=settings.planning, workflow_settings=settings.workflow
        ) as uow:
            second = await uow.heartbeat.claim_due_config(
                expected_version=cfg.version,
                next_check_at_ms=999_999,
            )
        assert first is True
        assert second is False
    finally:
        await database.dispose()


# ── 2. Commitment Memory Extraction, Resolution & Recall Filtering ──────────


@pytest.mark.asyncio
async def test_commitment_extraction_resolution_and_recall_exclusion(tmp_path: Path) -> None:
    database, settings, ctx = await _init_db_and_tenant(tmp_path)
    base_ms = int(datetime(2027, 1, 2, 10, 0, tzinfo=UTC).timestamp() * 1000)
    try:
        assert extract_due_at_ms("明天提交 Q4 报销单", now_ms=base_ms) == base_ms + 86_400_000
        cands = extract_memory_candidates(
            "记住下周三之前跟进合同审批进度。并且帮我盯着 OpenAI 定价更新。",
            now_ms=base_ms,
        )
        types = {c.memory_type for c in cands}
        assert "commitment" in types
        assert "watch_hint" in types

        async with TenantUnitOfWork(
            database, ctx, planning_settings=settings.planning, workflow_settings=settings.workflow
        ) as uow:
            await distill_and_save_memories(
                uow,
                user_text="记住明天之前提交 Q4 报销单，不要忘记。",
            )
            saved_commitments = await uow.memory.list_long_term(include_resolved=False)
            assert any(e.type == "commitment" and "报销单" in e.content for e in saved_commitments)

            cfg = await uow.heartbeat.get_or_create_config()
            signals_before = await collect_memory_signals(uow, cfg, now_ms=base_ms + 3_600_000)
            assert len(signals_before) == 1
            assert "报销单" in signals_before[0].summary

            # Now simulate user marking commitment done in natural language
            await distill_and_save_memories(
                uow,
                user_text="我刚刚已经提交了 Q4 报销单，这件事搞定了。",
            )

            unresolved = await uow.memory.list_long_term(include_resolved=False)
            assert not any("报销单" in e.content and e.type == "commitment" for e in unresolved)
            recalled = await uow.memory.query("报销单", top_k=10)
            assert not any("报销单" in e.content and e.metadata.get("resolved") for e in recalled)
            signals_after = await collect_memory_signals(uow, cfg, now_ms=base_ms + 86_400_000)
            assert signals_after == []
    finally:
        await database.dispose()


# ── 3. Stage 1 Collectors (Zero LLM) & Stage 2 Funnel Gates ────────────────


@pytest.mark.asyncio
async def test_stage1_collectors_zero_llm_and_ssrf_guard(tmp_path: Path) -> None:
    database, settings, ctx = await _init_db_and_tenant(tmp_path)
    ws_dir = (tmp_path / "workspaces" / ctx.tenant_id / ctx.workspace_id)
    ws_dir.mkdir(parents=True, exist_ok=True)
    t0 = int(time.time() * 1000) - 120_000

    class CountingRouter:
        def __init__(self) -> None:
            self.calls = 0

        async def completion(self, model, messages, **kwargs):
            del model, messages, kwargs
            self.calls += 1
            return SimpleNamespace(content='{"should_notify": false}', usage={"total_tokens": 10})

    counting_router = CountingRouter()
    try:
        # Run 1 with empty workspace -> skips Stage 2 with 0 LLM calls
        out1 = await execute_heartbeat_cycle(
            database=database,
            settings=settings,
            context=ctx,
            workspace_root=ws_dir,
            triage_router=counting_router,
            now_ms=t0,
            force_check=True,
        )
        assert out1.status == "skipped_no_changes"
        assert counting_router.calls == 0

        # Add a URL watch + Topic watch + Blocked private watch directly in DB
        async with TenantUnitOfWork(
            database, ctx, planning_settings=settings.planning, workflow_settings=settings.workflow
        ) as uow:
            await uow.heartbeat.upsert_config(enabled=True)
            await uow.heartbeat.record_check_state(checked_at_ms=t0)
            cfg = await uow.heartbeat.get_or_create_config()
            url_watch = await uow.heartbeat.create_watch(
                name="API Changelog",
                watch_type="url",
                target="https://example.com/changelog",
                criteria="new v2 release",
                interval_minutes=60,
                next_check_at_ms=t0,
            )
            ssrf_watch = await uow.heartbeat.create_watch(
                name="Metadata Probe",
                watch_type="url",
                target="http://169.254.169.254/latest/meta-data/",
                criteria="",
                interval_minutes=60,
                next_check_at_ms=t0,
            )
            topic_watch = await uow.heartbeat.create_watch(
                name="Python Release",
                watch_type="topic",
                target="python 3.13 release",
                criteria="final release",
                interval_minutes=60,
                next_check_at_ms=t0,
            )

            # Baseline poll: no diff yet
            html_v1 = "<html><body><p>Version 1.0 stable</p></body></html>"
            search_v1 = [{"url": "https://python.org/downloads/1", "title": "RC1", "snippet": "rc1"}]
            baseline_deltas = await collect_web_watch_signals(
                uow,
                cfg,
                now_ms=t0 + 1000,
                fetch_fn=lambda url: html_v1,
                search_fn=lambda q, n: search_v1,
                force_all=True,
            )
            assert baseline_deltas == []

            # Second poll with unchanged HTML & unchanged search -> still []
            unchanged_deltas = await collect_web_watch_signals(
                uow,
                cfg,
                now_ms=t0 + 2000,
                fetch_fn=lambda url: html_v1,
                search_fn=lambda q, n: search_v1,
                force_all=True,
            )
            assert unchanged_deltas == []

            # Third poll with updated HTML & new topic URL -> emits 2 deltas, SSRF watch blocked cleanly
            html_v2 = "<html><body><p>Version 2.0 released today!</p></body></html>"
            search_v2 = [
                {"url": "https://python.org/downloads/2", "title": "3.13.0 Final", "snippet": "released"}
            ]
            fetched_urls: list[str] = []

            def guarded_fetch(url: str) -> str:
                fetched_urls.append(url)
                return html_v2

            diff_deltas = await collect_web_watch_signals(
                uow,
                cfg,
                now_ms=t0 + 3000,
                fetch_fn=guarded_fetch,
                search_fn=lambda q, n: search_v2,
                force_all=True,
            )
            assert fetched_urls == ["https://example.com/changelog"]
            assert len(diff_deltas) == 2
            by_wid = {d.watch_id: d for d in diff_deltas}
            assert url_watch.watch_id in by_wid
            assert topic_watch.watch_id in by_wid
            assert ssrf_watch.watch_id not in by_wid
            assert "Version 2.0" in by_wid[url_watch.watch_id].evidence["diff_snippet"]

        # Workspace file diff collector test
        (ws_dir / "report.md").write_text("# Quarterly Summary\n", encoding="utf-8")
        async with TenantUnitOfWork(
            database, ctx, planning_settings=settings.planning, workflow_settings=settings.workflow
        ) as uow:
            cfg = await uow.heartbeat.get_or_create_config()
            ws_deltas, snap1 = await collect_workspace_diff_signals(
                uow, cfg, workspace_root=ws_dir, now_ms=t0 + 4000
            )
            assert len(ws_deltas) == 1
            assert "report.md" in ws_deltas[0].summary
            await uow.heartbeat.record_check_state(checked_at_ms=t0 + 4000, next_check_at_ms=t0 + 99999, snapshot=snap1)
            cfg2 = await uow.heartbeat.get_or_create_config()
            ws_deltas2, _ = await collect_workspace_diff_signals(
                uow, cfg2, workspace_root=ws_dir, now_ms=t0 + 5000
            )
            assert ws_deltas2 == []
    finally:
        await database.dispose()


@pytest.mark.asyncio
async def test_quiet_hours_morning_brief_dedupe_budgets_and_fail_closed(tmp_path: Path) -> None:
    database, settings, ctx = await _init_db_and_tenant(tmp_path)
    ws_dir = tmp_path / "workspaces" / ctx.tenant_id / ctx.workspace_id
    ws_dir.mkdir(parents=True, exist_ok=True)
    # 2027-01-02 08:15 Asia/Shanghai == 2027-01-02 00:15 UTC
    morning_ms = int(datetime(2027, 1, 2, 0, 15, tzinfo=UTC).timestamp() * 1000)
    # 2027-01-02 23:30 Asia/Shanghai == 2027-01-02 15:30 UTC
    night_ms = int(datetime(2027, 1, 2, 15, 30, tzinfo=UTC).timestamp() * 1000)

    try:
        assert validate_quiet_hours("22:00", "08:00") == ("22:00", "08:00")
        with pytest.raises(ValueError):
            validate_quiet_hours("25:00", "08:00")
        with pytest.raises(ValueError):
            validate_quiet_hours("22:00", None)

        async with TenantUnitOfWork(
            database, ctx, planning_settings=settings.planning, workflow_settings=settings.workflow
        ) as uow:
            cfg = await uow.heartbeat.upsert_config(
                enabled=True,
                morning_brief_enabled=True,
                morning_brief_cron="0 8 * * *",
                timezone="Asia/Shanghai",
                quiet_hours_start="22:00",
                quiet_hours_end="08:00",
                daily_token_budget=2000,
                max_notifications_per_day=2,
            )
        assert is_within_quiet_hours(night_ms, cfg) is True
        assert is_within_quiet_hours(morning_ms, cfg) is False
        assert morning_brief_slot_info(morning_ms, cfg) == (True, "2027-01-02")

        # Overnight quiet hours blocks execution with 0 LLM calls
        class SpyTriageRouter:
            def __init__(self) -> None:
                self.tools_seen: list[object] = []

            async def completion(self, model, messages, **kwargs):
                del model, messages
                self.tools_seen.append(kwargs.get("tools", "MISSING"))
                return SimpleNamespace(
                    content=json.dumps(
                        {
                            "should_notify": True,
                            "reason": "morning brief ready",
                            "alerts": [
                                {
                                    "category": "morning_brief",
                                    "title": "Good Morning Brief",
                                    "summary": "1 pending commitment today.",
                                    "suggested_prompt": "Review today plan.",
                                    "dedupe_key": "brief:2027-01-02",
                                }
                            ],
                        }
                    ),
                    usage={"total_tokens": 500},
                )

        spy = SpyTriageRouter()
        quiet_res = await execute_heartbeat_cycle(
            database=database,
            settings=settings,
            context=ctx,
            workspace_root=ws_dir,
            triage_router=spy,
            now_ms=night_ms,
        )
        assert quiet_res.status == "skipped_quiet_hours"
        assert spy.tools_seen == []

        # Fail-closed when no BYOK / triage_router and allow_platform_fallback = False
        fail_closed = await execute_heartbeat_cycle(
            database=database,
            settings=settings,
            context=ctx,
            workspace_root=ws_dir,
            now_ms=morning_ms,
        )
        assert fail_closed.status == "skipped_no_credentials"

        # Morning brief fires at 08:15 Asia/Shanghai with read-only tools=None
        brief_res = await execute_heartbeat_cycle(
            database=database,
            settings=settings,
            context=ctx,
            workspace_root=ws_dir,
            triage_router=spy,
            now_ms=morning_ms,
        )
        assert brief_res.status == "completed"
        assert brief_res.morning_brief_due is True
        assert spy.tools_seen == [None]
        assert len(brief_res.alerts) == 1
        assert brief_res.alerts[0].category == "morning_brief"

        # Same local day + same dedupe_key cooldown suppresses duplicate alert even with force_check=True
        async with TenantUnitOfWork(
            database, ctx, planning_settings=settings.planning, workflow_settings=settings.workflow
        ) as uow:
            await uow.memory.save(
                MemoryEntry(
                    content="Submit taxes",
                    type="commitment",
                    role="user",
                    session_id=None,
                    metadata={"due_at_ms": morning_ms, "resolved": False},
                )
            )
        deduped = await execute_heartbeat_cycle(
            database=database,
            settings=settings,
            context=ctx,
            workspace_root=ws_dir,
            triage_router=spy,
            now_ms=morning_ms + 60_000,
        )
        assert deduped.morning_brief_due is False
        assert deduped.alerts == ()

        # Exceeding heartbeat daily_token_budget skips triage cleanly
        async with TenantUnitOfWork(
            database, ctx, planning_settings=settings.planning, workflow_settings=settings.workflow
        ) as uow:
            await uow.heartbeat.add_daily_usage(
                tokens_delta=2000,
                notifications_delta=0,
                day_utc=utc_day_key(morning_ms + 120_000),
            )
        budget_res = await execute_heartbeat_cycle(
            database=database,
            settings=settings,
            context=ctx,
            workspace_root=ws_dir,
            triage_router=spy,
            now_ms=morning_ms + 120_000,
        )
        assert budget_res.status == "skipped_budget"

        # Raising heartbeat budget still respects tenant_daily_token_limit ceiling
        async with TenantUnitOfWork(
            database, ctx, planning_settings=settings.planning, workflow_settings=settings.workflow
        ) as uow:
            await uow.heartbeat.upsert_config(daily_token_budget=50000)
        limited_settings = settings.model_copy(
            update={"runtime": settings.runtime.model_copy(update={"tenant_daily_token_limit": 400})}
        )
        await record_tenant_usage(database, ctx, tokens=400, purpose="chat")
        global_res = await execute_heartbeat_cycle(
            database=database,
            settings=limited_settings,
            context=ctx,
            workspace_root=ws_dir,
            triage_router=spy,
            now_ms=morning_ms + 180_000,
            force_check=True,
        )
        assert global_res.status == "skipped_budget"
    finally:
        await database.dispose()


# ── 4. Multi-Surface Delivery, Push Deep Links, IM Cards & HTTP API ─────────


def test_im_proactive_cards_and_mobile_push_desensitization(tmp_path: Path) -> None:
    feishu_card = build_feishu_proactive_card(
        gateway_id="gw-1",
        title="Morning Brief",
        body="Summary only",
        alert_id="alert-1",
    )
    col_set = [el for el in feishu_card["body"]["elements"] if el.get("tag") == "column_set"][0]
    actions = [col["elements"][0] for col in col_set["columns"]]
    assert [a["value"]["decision"] for a in actions] == ["act", "dismiss", "mute"]
    assert all(a["value"]["kind"] == "heartbeat" and a["value"]["target_id"] == "alert-1" for a in actions)

    wecom_card = build_wecom_proactive_card(
        gateway_id="gw-1",
        task_id="task-1",
        title="Watch Update",
        body="Diff detected",
        alert_id="alert-2",
    )
    assert len(wecom_card["button_list"]) == 3
    parsed_keys = [json.loads(btn["key"]) for btn in wecom_card["button_list"]]
    assert [k["decision"] for k in parsed_keys] == ["act", "dismiss", "mute"]

    slack_blocks = build_slack_proactive_blocks(
        gateway_id="gw-1",
        title="Reminder",
        body="Check contract",
        alert_id="alert-3",
    )
    btns = [b for b in slack_blocks if b.get("type") == "actions"][0]["elements"]
    assert [json.loads(b["value"])["decision"] for b in btns] == ["act", "dismiss", "mute"]

    async def _check_push() -> None:
        from multiclaw.config.settings import MobileSettings
        from multiclaw.mobile.push import encrypt_push_token, push_token_digest
        from multiclaw.secrets.keyring import DeploymentKeyring

        db, _, ctx = await _init_db_and_tenant(tmp_path)
        delivered: list[dict] = []
        keyring = DeploymentKeyring(1, {1: b"h" * 32})

        def _handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode("utf-8"))
            if isinstance(payload, list):
                delivered.extend(payload)
                return httpx.Response(200, json={"data": [{"status": "ok"} for _ in payload]})
            delivered.append(payload)
            return httpx.Response(200, json={"data": {"status": "ok"}})

        try:
            async with AuthUnitOfWork(db) as uow:
                mobile_session_id, _ = await uow.mobile_sessions.create(
                    user_id=ctx.tenant_id,
                    device_name="Test Phone",
                    platform="ios",
                    ttl_seconds=3600,
                )
                token_str = "ExponentPushToken[hb-test-token]"
                secret_id, envelope = encrypt_push_token(
                    keyring,
                    user_id=ctx.tenant_id,
                    mobile_session_id=mobile_session_id,
                    provider="expo",
                    token=token_str,
                )
                await uow.mobile_push_devices.upsert(
                    user_id=ctx.tenant_id,
                    mobile_session_id=mobile_session_id,
                    platform="ios",
                    provider="expo",
                    events=("proactive_alert", "proactive_brief"),
                    token_digest=push_token_digest(token_str),
                    secret_id=secret_id,
                    envelope=envelope,
                )

            push = MobilePushService(
                database=db,
                settings=MobileSettings(
                    push_enabled=True,
                    expo_push_url="https://exp.host/--/api/v2/push/send",
                ),
                keyring=keyring,
                client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(_handler)),
            )
            sent = await push.notify(
                ctx.tenant_id,
                "proactive_alert",
                session_id=None,
                alert_id="alert-xyz",
            )
            assert sent == 1
            assert len(delivered) == 1
            msg = delivered[0]
            assert msg["data"]["alert_id"] == "alert-xyz"
            assert msg["data"]["deep_link"] == "multiclaw://alerts/alert-xyz"
            assert "secret" not in msg["body"].lower()
        finally:
            await db.dispose()

    asyncio.run(_check_push())


def test_heartbeat_api_im_cards_worker_and_cross_tenant_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_env(tmp_path, monkeypatch, heartbeat_enabled=True, im_enabled=True)
    import multiclaw.server as server

    with TestClient(server.app) as client:
        assert server.app.state.heartbeat_worker is not None
        assert server.app.state.proactive_dispatcher is not None

        headers_a, ctx_a = _seed_session_headers(server.app, client, "hb-a@example.com")

        caps = client.get("/api/runtime/capabilities", headers=headers_a)
        assert caps.status_code == 200
        assert caps.json()["heartbeat"]["enabled"] is True

        manual_run = client.post(
            "/api/heartbeat/run",
            json={"dry_run": True, "force_check": True},
            headers=headers_a,
        )
        assert manual_run.status_code == 200
        assert manual_run.json()["status"] == "skipped_no_changes"

        # Get & update config (with invalid quiet hours validation check)
        cfg_get = client.get("/api/heartbeat/config", headers=headers_a)
        assert cfg_get.status_code == 200
        assert cfg_get.json()["config"]["enabled"] is False

        bad_quiet = client.put(
            "/api/heartbeat/config",
            json={"quiet_hours_start": "99:99", "quiet_hours_end": "07:00"},
            headers=headers_a,
        )
        assert bad_quiet.status_code == 422

        cfg_put = client.put(
            "/api/heartbeat/config",
            json={
                "enabled": True,
                "interval_minutes": 30,
                "morning_brief_enabled": True,
                "morning_brief_cron": "0 8 * * *",
                "timezone": "Asia/Shanghai",
                "quiet_hours_start": "23:00",
                "quiet_hours_end": "07:00",
                "max_notifications_per_day": 8,
                "daily_token_budget": 20000,
            },
            headers=headers_a,
        )
        assert cfg_put.status_code == 200
        assert cfg_put.json()["config"]["enabled"] is True
        assert cfg_put.json()["config"]["quiet_hours_start"] == "23:00"

        # Watch creation: SSRF rejection, min interval rejection, allowed creation & PATCH
        ssrf_watch = client.post(
            "/api/heartbeat/watches",
            json={
                "name": "Localhost",
                "watch_type": "url",
                "target": "http://127.0.0.1:8080/internal",
                "interval_minutes": 30,
            },
            headers=headers_a,
        )
        assert ssrf_watch.status_code == 422

        fast_watch = client.post(
            "/api/heartbeat/watches",
            json={
                "name": "Too Fast",
                "watch_type": "topic",
                "target": "multiclaw release",
                "interval_minutes": 5,
            },
            headers=headers_a,
        )
        assert fast_watch.status_code == 422

        created_watch = client.post(
            "/api/heartbeat/watches",
            json={
                "name": "Docs Watch",
                "watch_type": "url",
                "target": "https://example.com/docs",
                "criteria": "major API update",
                "interval_minutes": 30,
            },
            headers=headers_a,
        )
        assert created_watch.status_code == 200
        watch_id = created_watch.json()["watch_id"]

        patched_watch = client.patch(
            f"/api/heartbeat/watches/{watch_id}",
            json={"criteria": "major v2 release"},
            headers=headers_a,
        )
        assert patched_watch.status_code == 200
        assert patched_watch.json()["criteria"] == "major v2 release"

        # Seed commitment memory + alert + IM gateway/binding to test full Inbox & IM card roundtrip
        assert client.portal is not None
        gw_id = client.post(
            "/api/im/gateways",
            json={
                "platform": "slack",
                "transport_mode": "webhook",
                "name": "HB Slack",
                "credentials": {"bot_token": "xoxb-hb-1", "signing_secret": "hb-sign-sec"},
            },
            headers=headers_a,
        ).json()["gateway_id"]
        pair_code = client.post(f"/api/im/gateways/{gw_id}/pairing-code", headers=headers_a).json()["code"]

        sent_cards: list[tuple[str, str, str]] = []
        sent_texts: list[tuple[str, str]] = []
        slack_provider = server.app.state.im_providers["slack"]

        async def mock_send_text(gw, creds, chat_id, text, *, reply_to_message_id=None, editable=False):
            del gw, creds, reply_to_message_id, editable
            sent_texts.append((chat_id, text))
            return "ts-text"

        async def mock_send_card(gw, creds, chat_id, *, title, body, alert_id):
            del gw, creds
            sent_cards.append((chat_id, title, alert_id))
            return "ts-card", True

        monkeypatch.setattr(slack_provider, "send_text", mock_send_text)
        monkeypatch.setattr(slack_provider, "send_proactive_card", mock_send_card)

        im_dispatcher: IMDispatcher = server.app.state.im_dispatcher
        client.portal.call(
            im_dispatcher.process_inbound_message,
            InboundMessageEvent(
                gateway_id=gw_id,
                platform="slack",
                external_event_id="hb-bind-1",
                external_message_id=None,
                external_chat_id="D_HB_1",
                external_user_id="U_HB_1",
                chat_scope="dm",
                mentioned_bot=False,
                text=f"/bind {pair_code}",
            ),
        )

        async def _seed_alerts_and_dispatch():
            async with TenantUnitOfWork(
                server.app.state.database,
                ctx_a,
                planning_settings=server.app.state.settings.planning,
                workflow_settings=server.app.state.settings.workflow,
            ) as uow:
                mem = await uow.memory.save(
                    MemoryEntry(
                        content="Renew TLS cert before Friday",
                        type="commitment",
                        role="user",
                        session_id=None,
                        metadata={"resolved": False},
                    )
                )
                a1 = await uow.heartbeat.create_alert(
                    category="memory_reminder",
                    dedupe_key="mem:tls",
                    title="TLS Certificate Due",
                    summary="Remember to renew TLS cert before Friday.",
                    evidence={"memory_ids": [mem.id]},
                    suggested_prompt="Check TLS cert renewal steps.",
                )
                a2 = await uow.heartbeat.create_alert(
                    category="watch_update",
                    dedupe_key="watch:docs",
                    title="Docs Watch Updated",
                    summary="Major API v2 documented.",
                    evidence={"watch_id": watch_id},
                    suggested_prompt="Summarize API v2 changes.",
                )
            await server.app.state.proactive_dispatcher.dispatch_alerts(ctx_a, [a1, a2])
            return mem.id, a1.alert_id, a2.alert_id

        mem_id, alert1_id, alert2_id = client.portal.call(_seed_alerts_and_dispatch)
        assert len(sent_cards) == 2
        assert {c[2] for c in sent_cards} == {alert1_id, alert2_id}

        # Alerts API list & detail
        listed = client.get("/api/heartbeat/alerts", headers=headers_a).json()
        assert listed["unread_count"] == 2
        assert len(listed["alerts"]) == 2
        detail = client.get(f"/api/heartbeat/alerts/{alert1_id}", headers=headers_a)
        assert detail.status_code == 200
        assert detail.json()["title"] == "TLS Certificate Due"

        # Act on alert1 via HTTP API (without executing agent loop)
        acted = client.post(
            f"/api/heartbeat/alerts/{alert1_id}/act",
            json={"execute": False},
            headers=headers_a,
        )
        assert acted.status_code == 200
        assert acted.json()["alert"]["status"] == "acted"
        assert acted.json()["session_id"]

        # Dismiss alert1 via HTTP API resolves linked memory_ids
        dismissed = client.post(
            f"/api/heartbeat/alerts/{alert1_id}/dismiss",
            json={"mute_watch": False},
            headers=headers_a,
        )
        assert dismissed.status_code == 200
        assert dismissed.json()["resolved_memory_ids"] == [mem_id]

        # Mute alert2 via IM interactive CardActionEvent -> marks dismissed and disables watch
        mute_res = client.portal.call(
            im_dispatcher.handle_card_action,
            CardActionEvent(
                gateway_id=gw_id,
                platform="slack",
                external_event_id="ca-hb-mute",
                external_user_id="U_HB_1",
                external_chat_id="D_HB_1",
                external_message_id="ts-card",
                action_kind="heartbeat",
                decision="mute",
                target_id=alert2_id,
                version=1,
            ),
        )
        assert mute_res is None
        watches_after = client.get("/api/heartbeat/watches", headers=headers_a).json()["watches"]
        assert watches_after[0]["enabled"] is False
        alert2_after = client.get(f"/api/heartbeat/alerts/{alert2_id}", headers=headers_a).json()
        assert alert2_after["status"] == "dismissed"

        # Act decision via IM interactive CardActionEvent binds an active session without SQLite UOW lock
        async def _seed_act_alert() -> str:
            async with TenantUnitOfWork(
                server.app.state.database,
                ctx_a,
                planning_settings=server.app.state.settings.planning,
                workflow_settings=server.app.state.settings.workflow,
            ) as uow:
                a3 = await uow.heartbeat.create_alert(
                    category="workspace_digest",
                    dedupe_key="ws:act-test",
                    title="Workspace Digest",
                    summary="Review report.md changes.",
                    suggested_prompt="Review report.md updates.",
                )
                return a3.alert_id

        alert3_id = client.portal.call(_seed_act_alert)
        acted_prompts: list[str] = []

        class FakeActAgent:
            async def handle_message_stream(self, user_input, **kwargs):
                del kwargs
                acted_prompts.append(user_input)
                yield {"type": "done", "content": "Reviewed.", "data": {}}

        fake_rt = SimpleNamespace(
            runtime_instance_id="rt-hb-act",
            workspace_root=tmp_path / "workspaces",
            agent=FakeActAgent(),
            event_router=None,
            recovery_continuation=None,
            planning_policy=None,
            plan_generator=None,
            begin_run=lambda: SimpleNamespace(close=lambda: None),
        )

        async def _fake_acquire(context):
            del context
            return fake_rt

        monkeypatch.setattr(server.app.state.runtime_pool, "acquire", _fake_acquire)
        client.portal.call(
            im_dispatcher.handle_card_action,
            CardActionEvent(
                gateway_id=gw_id,
                platform="slack",
                external_event_id="ca-hb-act",
                external_user_id="U_HB_1",
                external_chat_id="D_HB_1",
                external_message_id="ts-card-act",
                action_kind="heartbeat",
                decision="act",
                target_id=alert3_id,
                version=1,
            ),
        )
        alert3_after = client.get(f"/api/heartbeat/alerts/{alert3_id}", headers=headers_a).json()
        assert alert3_after["status"] == "acted"
        assert alert3_after["session_id"] is not None

        # Worker run_once processes a due config cleanly
        async def _mark_due() -> None:
            async with TenantUnitOfWork(
                server.app.state.database,
                ctx_a,
                planning_settings=server.app.state.settings.planning,
                workflow_settings=server.app.state.settings.workflow,
            ) as uow:
                await uow.heartbeat.upsert_config(
                    enabled=True,
                    next_check_at_ms=int(time.time() * 1000) - 5000,
                    update_next_check=True,
                )

        client.portal.call(_mark_due)
        processed = client.portal.call(server.app.state.heartbeat_worker.run_once)
        assert processed == 1

        # Cross-tenant isolation: Tenant B gets 404 on Tenant A watch and alert
        headers_b, _ = _seed_session_headers(server.app, client, "hb-b@example.com")
        assert client.get(f"/api/heartbeat/alerts/{alert1_id}", headers=headers_b).status_code == 404
        assert client.post(
            f"/api/heartbeat/alerts/{alert1_id}/act", json={"execute": False}, headers=headers_b
        ).status_code == 404
        assert client.patch(
            f"/api/heartbeat/watches/{watch_id}", json={"enabled": True}, headers=headers_b
        ).status_code == 404
        assert client.delete(f"/api/heartbeat/watches/{watch_id}", headers=headers_b).status_code == 404
