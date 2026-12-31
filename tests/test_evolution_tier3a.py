import pytest

from test_collaboration_store import scope  # noqa: F401  (fixture)
from test_evolution import _fail_run
from multiclaw.config import Settings
from multiclaw.config.settings import EvolutionSettings
from multiclaw.evolution import harness_params
from multiclaw.evolution.benchmark import BenchmarkResult
from multiclaw.evolution.errors import EvolutionConflict
from multiclaw.evolution.facade import EvolutionReadFacade
from multiclaw.evolution.service import EvolutionService


class FakeBenchmark:
    """Score table keyed by repeat limit; None (defaults) scores 0.5."""

    def __init__(self, scores, tasks=5):
        self.scores, self.tasks = scores, tasks

    async def evaluate(self, params, *, anchors):
        key = None if params is None else params.get("no_progress_repeat_limit")
        return BenchmarkResult(self.scores.get(key, 0.5), self.tasks)


def cfg(**kwargs):
    return EvolutionSettings(enabled=True, mode="auto_tier1", allowed_tiers=["tier1", "tier3a"], **kwargs)


async def _trace(database, context, service):
    run_ctx = await _fail_run(database, context, Settings(_config_file="/nonexistent"))
    trace = await service.on_run_terminal(run_ctx, "failed_terminal")
    assert trace is not None
    return trace.trace_id


def test_validation_rejects_unknown_out_of_range_and_non_integers():
    assert harness_params.validate_params({"no_progress_repeat_limit": 4}) == {"no_progress_repeat_limit": 4}
    for bad in ({}, {"max_tool_rounds": 3}, {"no_progress_repeat_limit": 11}, {"no_progress_repeat_limit": 1},
                {"reflection_max_attempts": True}, {"reflection_max_attempts": 1.5}, "x"):
        with pytest.raises(EvolutionConflict):
            harness_params.validate_params(bad)


def test_apply_params_copies_settings():
    base = Settings(_config_file="/nonexistent")
    patched = harness_params.apply_params(base, {"no_progress_repeat_limit": 6, "reflection_max_attempts": 2})
    assert (patched.agent.no_progress_repeat_limit, patched.agent.reflection_max_attempts) == (6, 2)
    assert base.agent.no_progress_repeat_limit == 3


async def test_manual_approval_only_even_in_auto_mode_and_rollback_restores_previous(scope):  # noqa: F811
    database, context = scope
    service = EvolutionService(database, cfg(), benchmark=FakeBenchmark({5: 0.8, 7: 0.9}))
    trace_id = await _trace(database, context, service)

    first = await service.propose_params(context, trace_id=trace_id, params={"no_progress_repeat_limit": 5})
    assert first["status"] == "verified"  # auto_tier1 never promotes tier3a
    assert await service.registry.list_artifacts(context, tier="tier3a") == []
    with pytest.raises(EvolutionConflict):
        await service.approve(context, first["proposal_id"], expected_version=first["version"],
                              expected_digest=first["candidate_digest"], automatic=True)
    a1 = await service.approve(context, first["proposal_id"], expected_version=first["version"],
                               expected_digest=first["candidate_digest"])
    facade = EvolutionReadFacade(service.registry, cfg())
    assert await facade.harness_params(context) == {"no_progress_repeat_limit": 5}

    second = await service.propose_params(context, trace_id=trace_id, params={"no_progress_repeat_limit": 7})
    a2 = await service.approve(context, second["proposal_id"], expected_version=second["version"],
                               expected_digest=second["candidate_digest"])
    assert await facade.harness_params(context) == {"no_progress_repeat_limit": 7}
    await service.rollback(context, a2["artifact_id"], expected_version=a2["version"])
    assert await facade.harness_params(context) == {"no_progress_repeat_limit": 5}
    assert a1["artifact_id"]


async def test_dual_baseline_blocks_regression_against_defaults_and_active(scope):  # noqa: F811
    database, context = scope
    service = EvolutionService(database, cfg(), benchmark=FakeBenchmark({4: 0.4, 5: 0.8, 6: 0.7}))
    trace_id = await _trace(database, context, service)
    below_v0 = await service.propose_params(context, trace_id=trace_id, params={"no_progress_repeat_limit": 4})
    assert below_v0["status"] == "rejected"
    good = await service.propose_params(context, trace_id=trace_id, params={"no_progress_repeat_limit": 5})
    await service.approve(context, good["proposal_id"], expected_version=good["version"],
                          expected_digest=good["candidate_digest"])
    worse_than_active = await service.propose_params(context, trace_id=trace_id, params={"no_progress_repeat_limit": 6})
    assert worse_than_active["status"] == "rejected"
    # regret ledger blocks resubmission of a rejected candidate
    with pytest.raises(EvolutionConflict):
        await service.propose_params(context, trace_id=trace_id, params={"no_progress_repeat_limit": 4})


async def test_too_few_tasks_and_missing_runner_never_verify(scope):  # noqa: F811
    database, context = scope
    thin = EvolutionService(database, cfg(), benchmark=FakeBenchmark({5: 0.9}, tasks=1))
    trace_id = await _trace(database, context, thin)
    assert (await thin.propose_params(context, trace_id=trace_id,
                                      params={"no_progress_repeat_limit": 5}))["status"] == "rejected"
    bare = EvolutionService(database, cfg())
    assert (await bare.propose_params(context, trace_id=trace_id,
                                      params={"reflection_max_attempts": 2}))["status"] == "failed"


async def test_disabled_by_default_tier_and_invalid_params(scope):  # noqa: F811
    database, context = scope
    default = EvolutionService(database, EvolutionSettings(enabled=True, mode="propose_only"),
                               benchmark=FakeBenchmark({5: 0.9}))
    trace_id = await _trace(database, context, default)
    with pytest.raises(EvolutionConflict):
        await default.propose_params(context, trace_id=trace_id, params={"no_progress_repeat_limit": 5})
    enabled = EvolutionService(database, cfg(), benchmark=FakeBenchmark({}))
    with pytest.raises(EvolutionConflict):
        await enabled.propose_params(context, trace_id=trace_id, params={"unknown": 1})
    assert await EvolutionReadFacade(default.registry, EvolutionSettings(enabled=True)).harness_params(context) == {}
