from uuid import uuid4

import pytest
from sqlalchemy import select

from test_collaboration_store import scope  # noqa: F401  (fixture)
from multiclaw.config import Settings
from multiclaw.config.settings import EvolutionSettings
from multiclaw.evolution.models import failure_signature, normalize_error, sanitize_summary
from multiclaw.evolution.service import EvolutionService
from multiclaw.storage.schema import evolution_traces
from multiclaw.workflow.coordinator import WorkflowCoordinator
from multiclaw.workflow.models import RunStatus


def test_defaults_are_disabled_and_observe_only():
    cfg = Settings(_config_file="/nonexistent").evolution
    assert cfg.enabled is False and cfg.mode == "observe_only" and cfg.allowed_tiers == ["tier1"]


def test_toml_section_is_mapped(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text('[evolution]\nenabled = true\nmode = "propose_only"\ncooldown_minutes = 10\n')
    cfg = Settings(_config_file=str(path)).evolution
    assert cfg.enabled and cfg.mode == "propose_only" and cfg.cooldown_minutes == 10


def test_signature_ignores_volatile_tokens_but_separates_shapes():
    a = failure_signature(outcome_status="failed_terminal", tool_name="shell",
                          message=f"exit 12 at /tmp/x/y/z {uuid4()}")
    b = failure_signature(outcome_status="failed_terminal", tool_name="shell",
                          message=f"exit 99 at /var/a/b/c {uuid4()}")
    c = failure_signature(outcome_status="failed_terminal", tool_name="read_file")
    assert a == b != c and a.startswith("sha256:")
    assert "<id>" in normalize_error(str(uuid4()))


def test_summary_is_redacted_and_bounded():
    text = sanitize_summary({"api_key": "sk-secret-value", "note": "x" * 20000})
    assert "sk-secret-value" not in text and len(text) < 9000


async def _fail_run(database, context, settings):
    coordinator = WorkflowCoordinator(database, settings=settings)
    lease = await coordinator.start_run(context.for_run(context.session_id, str(uuid4())), "test-instance")
    run_ctx = lease.context
    await coordinator.finish_run_with_checkpoint(lease, RunStatus.FAILED_TERMINAL)
    return run_ctx


async def _traces(database):
    async with database.connect() as conn:
        return (await conn.execute(select(evolution_traces))).mappings().all()


async def test_disabled_service_records_nothing(scope):  # noqa: F811
    database, context = scope
    settings = Settings(_config_file="/nonexistent")
    service = EvolutionService(database, settings.evolution)
    run_ctx = await _fail_run(database, context, settings)
    assert await service.on_run_terminal(run_ctx, "failed_terminal") is None
    assert await _traces(database) == []


async def test_failed_run_is_traced_once_with_cooldown(scope):  # noqa: F811
    database, context = scope
    settings = Settings(_config_file="/nonexistent")
    service = EvolutionService(database, EvolutionSettings(enabled=True))
    first = await _fail_run(database, context, settings)
    trace = await service.on_run_terminal(first, "failed_terminal")
    assert trace is not None and trace.proposal_eligible
    assert await service.on_run_terminal(first, "failed_terminal") is None  # idempotent per run
    second = await _fail_run(database, context, settings)
    again = await service.on_run_terminal(second, "failed_terminal")
    assert again is not None and not again.proposal_eligible  # same signature inside cooldown
    rows = await _traces(database)
    assert len(rows) == 2 and all(r["tenant_id"] == context.tenant_id for r in rows)


async def test_cancelled_runs_and_revoked_tenants_are_ignored(scope):  # noqa: F811
    database, context = scope
    settings = Settings(_config_file="/nonexistent")
    service = EvolutionService(database, EvolutionSettings(enabled=True))
    run_ctx = await _fail_run(database, context, settings)
    assert await service.on_run_terminal(run_ctx, "cancelled") is None
    await service.revoke(context.tenant_id)
    assert await service.on_run_terminal(run_ctx, "failed_terminal") is None
    assert await _traces(database) == []


async def test_coordinator_observer_hook_fires_after_terminal_commit(scope):  # noqa: F811
    database, context = scope
    settings = Settings(_config_file="/nonexistent")
    service = EvolutionService(database, EvolutionSettings(enabled=True))
    WorkflowCoordinator.terminal_observer = service.on_run_terminal
    try:
        await _fail_run(database, context, settings)
    finally:
        WorkflowCoordinator.terminal_observer = None
    assert len(await _traces(database)) == 1
