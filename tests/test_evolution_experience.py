from uuid import uuid4

import pytest
from sqlalchemy import insert

from test_collaboration_store import scope  # noqa: F401  (fixture)
from multiclaw.agent.context import ContextBuilder, ContextRequest
from multiclaw.config import Settings
from multiclaw.config.settings import EvolutionSettings
from multiclaw.evolution.errors import EvolutionConflict, EvolutionNotFound
from multiclaw.evolution.experience import ExperienceHit, ExperienceStore
from multiclaw.evolution.service import EvolutionService
from multiclaw.storage.schema import tool_executions
from multiclaw.tenancy.context import TenantContext
from multiclaw.workflow.coordinator import WorkflowCoordinator
from multiclaw.workflow.models import RunStatus


async def _run(database, context, settings, status, executions=()):
    coordinator = WorkflowCoordinator(database, settings=settings)
    lease = await coordinator.start_run(context.for_run(context.session_id, str(uuid4())), "t")
    run_ctx = lease.context
    async with database.write_transaction() as conn:
        for index, (tool, state) in enumerate(executions):
            await conn.execute(insert(tool_executions).values(
                execution_id=str(uuid4()), tenant_id=run_ctx.tenant_id, workspace_id=run_ctx.workspace_id,
                session_id=run_ctx.session_id, run_id=run_ctx.run_id, tool_call_id=f"c{index}",
                tool_name=tool, tool_kind="builtin", execution_status=state,
                recovery_strategy="manual_uncertain", input_payload_json="{}", input_hash="h",
                schema_version=1, version=1, created_at=1000 + index, updated_at=1000 + index))
    await coordinator.finish_run_with_checkpoint(lease, status)
    return run_ctx


# ---- store -------------------------------------------------------------

async def test_verified_lesson_requires_completed_evidence_run(scope):  # noqa: F811
    database, context = scope
    settings = Settings(_config_file="/nonexistent")
    store = ExperienceStore(database)
    with pytest.raises(EvolutionConflict):
        await store.add(context, kind="verified_lesson", trigger_signature="tool:shell", content="x")
    with pytest.raises(EvolutionConflict):  # user claims are not evidence
        await store.add(context, kind="verified_lesson", trigger_signature="tool:shell", content="x",
                        evidence_run_id=str(uuid4()))
    failed = await _run(database, context, settings, RunStatus.FAILED_TERMINAL)
    with pytest.raises(EvolutionConflict):
        await store.add(context, kind="verified_lesson", trigger_signature="tool:shell", content="x",
                        evidence_run_id=failed.run_id)
    done = await _run(database, context, settings, RunStatus.COMPLETED)
    lesson = await store.add(context, kind="verified_lesson", trigger_signature="tool:shell",
                             content="Check exit codes", evidence_run_id=done.run_id)
    assert lesson["verification_status"] == "verified" and lesson["evidence_run_id"] == done.run_id
    foreign = TenantContext(str(uuid4()), context.workspace_id)
    with pytest.raises(EvolutionConflict):  # evidence from another scope does not count
        await store.add(foreign, kind="verified_lesson", trigger_signature="t", content="x",
                        evidence_run_id=done.run_id)


async def test_preference_redaction_duplicates_and_isolation(scope):  # noqa: F811
    database, context = scope
    store = ExperienceStore(database)
    a = await store.add(context, kind="preference", trigger_signature="style",
                        content="Reply in Chinese. api_key=sk-very-secret")
    assert "sk-very-secret" not in a["content_redacted"] and a["verification_status"] == "unverified"
    b = await store.add(context, kind="preference", trigger_signature="style",
                        content="Reply in Chinese. api_key=sk-very-secret")
    assert b["experience_id"] == a["experience_id"] and b["success_count"] == 1
    assert len(await store.list(context)) == 1
    foreign = TenantContext(str(uuid4()), context.workspace_id)
    assert await store.list(foreign) == []
    with pytest.raises(EvolutionNotFound):
        await store.get(foreign, a["experience_id"])
    with pytest.raises(EvolutionConflict):
        await store.add(context, kind="gossip", trigger_signature="x", content="y")


async def test_retire_cas(scope):  # noqa: F811
    database, context = scope
    store = ExperienceStore(database)
    item = await store.add(context, kind="preference", trigger_signature="s", content="short answers")
    with pytest.raises(EvolutionConflict):
        await store.retire(context, item["experience_id"], expected_version=9)
    done = await store.retire(context, item["experience_id"], expected_version=item["version"])
    assert done["status"] == "retired"
    with pytest.raises(EvolutionNotFound):
        await store.retire(TenantContext(str(uuid4()), context.workspace_id), item["experience_id"],
                           expected_version=1)


async def test_selection_ranks_by_relevance_and_respects_bounds(scope):  # noqa: F811
    database, context = scope
    settings = Settings(_config_file="/nonexistent")
    store = ExperienceStore(database)
    done = await _run(database, context, settings, RunStatus.COMPLETED)
    await store.add(context, kind="verified_lesson", trigger_signature="tool:pytest",
                    content="pytest fixtures need the scope fixture for database tests", evidence_run_id=done.run_id)
    await store.add(context, kind="verified_lesson", trigger_signature="tool:docker",
                    content="docker build needs buildkit enabled", evidence_run_id=done.run_id)
    await store.add(context, kind="preference", trigger_signature="style", content="Answer briefly")
    await store.add(context, kind="preference", trigger_signature="style2", content="Use bullet lists")
    hits = await store.select_hits(context, "why does pytest fail on the database fixture")
    kinds = [h.kind for h in hits]
    assert hits[0].kind == "verified_lesson" and "pytest" in hits[0].text
    assert all("docker" not in h.text for h in hits)  # irrelevant lesson excluded
    assert kinds.count("preference") <= 1
    assert await store.select_hits(context, "pytest database fixture", token_cap=1) == []
    assert len(await store.select_hits(context, "pytest database fixture", top_k=1)) == 1
    assert await store.select_hits(TenantContext(str(uuid4()), context.workspace_id), "pytest") == []


async def test_credit_assignment_prunes_persistent_losers(scope):  # noqa: F811
    database, context = scope
    store = ExperienceStore(database)
    item = await store.add(context, kind="preference", trigger_signature="s", content="always use tabs")
    for _ in range(3):
        await store.record_outcome(context, [item["experience_id"]], success=False)
    after = await store.get(context, item["experience_id"])
    assert after["status"] == "retired" and after["utility_score"] < 0.3


async def test_curation_is_itemized_and_bounded(scope):  # noqa: F811
    database, context = scope
    store = ExperienceStore(database)
    [item] = await store.curate(context, [{"op": "add", "kind": "preference", "trigger_signature": "s",
                                           "content": "v1 note"}])
    [new] = await store.curate(context, [{"op": "supersede", "experience_id": item["experience_id"],
                                          "content": "v2 note"}])
    assert (await store.get(context, item["experience_id"]))["status"] == "retired"
    assert new["content_redacted"] == "v2 note" and new["status"] == "active"
    with pytest.raises(EvolutionConflict):
        await store.curate(context, [{"op": "rewrite_all"}])
    with pytest.raises(EvolutionConflict):
        await store.curate(context, [{"op": "retire", "experience_id": "x"}] * 11)


# ---- service + context builder ----------------------------------------

async def test_service_learns_recovery_and_credits_outcomes(scope):  # noqa: F811
    database, context = scope
    settings = Settings(_config_file="/nonexistent")
    cfg = EvolutionSettings(enabled=True, allowed_tiers=["tier1", "tier2"])
    service = EvolutionService(database, cfg)
    ok_ctx = await _run(database, context, settings, RunStatus.COMPLETED,
                        [("shell", "failed_terminal"), ("shell", "succeeded"), ("read_file", "succeeded")])
    await service.on_run_terminal(ok_ctx, "completed")
    [lesson] = await service.experiences.list(context)
    assert lesson["kind"] == "verified_lesson" and lesson["trigger_signature"] == "tool:shell"
    assert lesson["evidence_run_id"] == ok_ctx.run_id

    hits = [ExperienceHit(lesson["experience_id"], "verified_lesson", "t", 1.0)]
    later = await _run(database, context, settings, RunStatus.FAILED_TERMINAL)
    await service.note_experience_hits(later, hits)
    await service.on_run_terminal(later, "failed_terminal")
    after = await service.experiences.get(context, lesson["experience_id"])
    assert after["hit_count"] == 1 and after["failure_count"] == 1


async def test_tier2_disabled_by_default_is_inert(scope):  # noqa: F811
    database, context = scope
    settings = Settings(_config_file="/nonexistent")
    service = EvolutionService(database, EvolutionSettings(enabled=True))
    assert await service.experience_hits(context, "anything") == []
    ok_ctx = await _run(database, context, settings, RunStatus.COMPLETED,
                        [("shell", "failed_terminal"), ("shell", "succeeded")])
    await service.on_run_terminal(ok_ctx, "completed")
    assert await service.experiences.list(context) == []


class _Memory:
    async def recent(self, context, limit, entry_type=None):
        return []

    async def query(self, context, text, top_k=5):
        return []


def _request(context):
    return ContextRequest(system_prompt="sys", user_input="pytest database fixture", context=context,
                          context_window_limit=8000)


@pytest.mark.parametrize("progressive", [False, True])
async def test_context_builder_injects_bounded_experiences(progressive):
    ctx = TenantContext(str(uuid4()), str(uuid4()))
    noted = []

    class Provider:
        async def experience_hits(self, context, query):
            return [ExperienceHit("e1", "verified_lesson", "use the scope fixture", 1.0)]

        async def note_experience_hits(self, context, hits):
            noted.append([h.experience_id for h in hits])

    builder = ContextBuilder(_Memory(), recent_turns=2, context_history_ratio=0.5,
                             progressive_enabled=progressive, experience_provider=Provider())
    messages = await builder.build(_request(ctx))
    notes = [m for m in messages if "experience notes" in m["content"]]
    assert len(notes) == 1 and "use the scope fixture" in notes[0]["content"] and noted == [["e1"]]
    assert messages[-1]["role"] == "user"


async def test_context_builder_ignores_missing_or_failing_provider():
    ctx = TenantContext(str(uuid4()), str(uuid4()))
    baseline = await ContextBuilder(_Memory(), 2, 0.5).build(_request(ctx))

    class Broken:
        async def experience_hits(self, context, query):
            raise RuntimeError("db down")

    broken = await ContextBuilder(_Memory(), 2, 0.5, experience_provider=Broken()).build(_request(ctx))
    assert [m["role"] for m in broken] == [m["role"] for m in baseline]
