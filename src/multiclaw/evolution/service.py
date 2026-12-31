"""EvolutionService: lifecycle owner for tracing; inert unless explicitly enabled."""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

from multiclaw.evolution import harness_params
from multiclaw.evolution.benchmark import BenchmarkRunner, dual_baseline_gate
from multiclaw.evolution.collector import TraceCollector
from multiclaw.evolution.errors import EvolutionConflict, EvolutionNotFound
from multiclaw.evolution.experience import ExperienceHit, ExperienceStore
from multiclaw.evolution.models import TraceRecord
from multiclaw.evolution.proposer import SkillProposer
from multiclaw.evolution.registry import ArtifactRegistry
from multiclaw.evolution.sandbox_runner import staging_snapshot
from multiclaw.evolution.verifier import EvidenceGate, ReplayRunner
from multiclaw.tenancy.context import TenantContext

logger = logging.getLogger(__name__)


class EvolutionService:
    def __init__(self, database: Any, settings: Any, *, proposer: SkillProposer | None = None,
                 replay: ReplayRunner | None = None, workspace_resolver: Any = None,
                 benchmark: BenchmarkRunner | None = None) -> None:
        self._benchmark = benchmark
        self._database = database
        self._settings = settings
        self._collector = TraceCollector(settings)
        self.registry = ArtifactRegistry(database)
        self.experiences = ExperienceStore(database)
        self._run_hits: dict[tuple[str, str], list[str]] = {}
        self._proposer = proposer
        self._gate = EvidenceGate(settings, replay)
        self._workspace_resolver = workspace_resolver
        self._tasks: dict[str, set[asyncio.Task]] = {}
        self._tenant_locks: dict[str, asyncio.Lock] = {}
        self._revoked: set[str] = set()
        self._closed = False

    @property
    def enabled(self) -> bool:
        return bool(self._settings.enabled) and not self._closed

    async def on_run_terminal(self, context: TenantContext, outcome_status: str) -> TraceRecord | None:
        """Archive a redacted trace for a failed terminal run. Never raises."""
        if not self.enabled or context.tenant_id in self._revoked:
            return None
        await self._credit_and_reflect(context, outcome_status)
        try:
            async with self._database.write_transaction() as conn:
                trace = await self._collector.collect(conn, context, outcome_status=outcome_status)
        except Exception as error:  # observation must never affect the run
            logger.warning("evolution trace failed error_type=%s", type(error).__name__)
            return None
        if trace is not None and self._proposals_allowed() and trace.proposal_eligible:
            self._spawn(context, trace.trace_id)
        return trace

    @property
    def tier2_enabled(self) -> bool:
        return self.enabled and "tier2" in self._settings.allowed_tiers

    async def experience_hits(self, context: TenantContext, query: str) -> list[ExperienceHit]:
        """Bounded Tier 2 retrieval for the ContextBuilder; empty (no I/O) unless tier2 is enabled."""
        if not self.tier2_enabled or context.tenant_id in self._revoked:
            return []
        try:
            return await self.experiences.select_hits(context, query, top_k=3, token_cap=300)
        except Exception as error:
            logger.warning("experience retrieval failed error_type=%s", type(error).__name__)
            return []

    async def note_experience_hits(self, context: TenantContext, hits: list[ExperienceHit]) -> None:
        if not hits or not self.tier2_enabled:
            return
        ids = [h.experience_id for h in hits]
        if context.run_id:
            if len(self._run_hits) >= 1000:
                self._run_hits.pop(next(iter(self._run_hits)))
            self._run_hits[(context.tenant_id, context.run_id)] = ids
        try:
            await self.experiences.record_hits(context, ids)
        except Exception as error:
            logger.warning("experience hit record failed error_type=%s", type(error).__name__)

    async def _credit_and_reflect(self, context: TenantContext, outcome_status: str) -> None:
        """Tier 2: attribute the run outcome to used experiences; learn evidence-bound recoveries."""
        if not self.tier2_enabled or context.run_id is None:
            return
        try:
            ids = self._run_hits.pop((context.tenant_id, context.run_id), [])
            if ids and outcome_status != "cancelled":
                await self.experiences.record_outcome(context, ids, success=outcome_status == "completed")
            if outcome_status == "completed":
                for tool, status in (await self.experiences.recovered_tools(context, context.run_id))[:2]:
                    await self.experiences.add(
                        context, kind="verified_lesson", trigger_signature=f"tool:{tool}",
                        content=f"Tool {tool} reported {status} before succeeding on a later attempt in a completed run.",
                        evidence_run_id=context.run_id, confidence=0.4)
        except Exception as error:
            logger.warning("experience reflection failed error_type=%s", type(error).__name__)

    def _proposals_allowed(self) -> bool:
        return (self._proposer is not None and self._settings.mode != "observe_only"
                and "tier1" in self._settings.allowed_tiers)

    def _spawn(self, context: TenantContext, trace_id: str) -> None:
        task = asyncio.create_task(self._safe_propose(context, trace_id))
        bucket = self._tasks.setdefault(context.tenant_id, set())
        bucket.add(task)
        task.add_done_callback(bucket.discard)

    async def _safe_propose(self, context: TenantContext, trace_id: str) -> None:
        try:
            await self.propose_for_trace(context, trace_id)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.warning("evolution proposal failed error_type=%s", type(error).__name__)

    async def wait_idle(self) -> None:
        pending = [t for bucket in self._tasks.values() for t in bucket]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def propose_for_trace(self, context: TenantContext, trace_id: str) -> dict[str, Any] | None:
        """Diagnose -> propose -> verify. Never activates unless mode and evidence both allow it."""
        if not self.enabled or not self._proposals_allowed() or context.tenant_id in self._revoked:
            return None
        lock = self._tenant_locks.setdefault(context.tenant_id, asyncio.Lock())
        async with lock:  # one background evolution job per tenant at a time
            registry = self.registry
            if await registry.search_tokens_today(context) >= self._settings.daily_token_budget:
                return None
            trace = await registry.get_trace(context, trace_id)
            if trace is None:
                return None
            summary = json.loads(trace["redacted_summary_json"])
            active = await registry.list_artifacts(context, tier="tier1", active_only=True)
            regrets = [p["target_key"] for p in await registry.list_proposals(context, "rejected", 10)]
            candidate = await self._proposer.propose(
                context, summary, existing=[a["target_key"] for a in active], regrets=regrets)
            if candidate is None or context.tenant_id in self._revoked:
                return None
            if await registry.is_regretted(context, candidate.digest):
                return None
            base = next((a for a in active if a["target_key"] == candidate.name), None)
            proposal = await registry.create_proposal(
                context, trace_id=trace_id, tier="tier1", target_key=candidate.name,
                signature=trace["failure_signature"], candidate_digest=candidate.digest,
                payload={"action": "update" if base else "create", "name": candidate.name,
                         "content": candidate.content},
                rationale=json.dumps(summary)[:1000], base_artifact_id=base["artifact_id"] if base else None,
                base_digest=base["content_digest"] if base else None, search_tokens=candidate.tokens)
            return await self._verify(context, proposal, candidate.content, base["content_payload"] if base else None)

    async def _verify(self, context: TenantContext, proposal: dict[str, Any], content: str,
                      base_content: str | None) -> dict[str, Any]:
        registry, pid = self.registry, proposal["proposal_id"]
        proposal = await registry.transition(context, pid, expected_version=proposal["version"],
                                             allowed_from={"draft"}, to="verifying")
        anchors = await registry.eval_anchors(context, self._settings.max_regression_anchors)
        report = None
        try:
            staging = self._staging(context, pid, proposal["target_key"], content)
            if staging is not None:
                async with staging:
                    report = await self._gate.verify(
                        content=content, expected_name=proposal["target_key"], base_content=base_content,
                        anchors=anchors, search_tokens=proposal["search_tokens"])
            else:
                report = await self._gate.verify(
                    content=content, expected_name=proposal["target_key"], base_content=base_content,
                    anchors=anchors, search_tokens=proposal["search_tokens"])
        except Exception as error:
            logger.warning("evolution verification failed error_type=%s", type(error).__name__)
        if report is None:
            return await registry.transition(context, pid, expected_version=proposal["version"],
                                             allowed_from={"verifying"}, to="failed")
        data = report.to_dict()
        await registry.add_verification(context, pid, data)
        if not report.passed:
            return await registry.transition(context, pid, expected_version=proposal["version"],
                                             allowed_from={"verifying"}, to="rejected")
        proposal = await registry.transition(context, pid, expected_version=proposal["version"],
                                             allowed_from={"verifying"}, to="verified")
        if self._settings.mode == "auto_tier1" and report.auto_promotable and report.verifier_level == "L2":
            await self.approve(context, pid, expected_version=proposal["version"],
                               expected_digest=proposal["candidate_digest"], automatic=True)
            proposal = await registry.get_proposal(context, pid)
        return proposal

    def _staging(self, context: TenantContext, proposal_id: str, name: str, content: str):
        """Staging snapshot for replay runners; skipped when no workspace is resolvable."""
        resolver = self._workspace_resolver
        if resolver is None or self._gate._replay is None:
            return None
        workspace = Path(resolver.resolve(context))
        return staging_snapshot(workspace, workspace.parent, proposal_id, name, content)

    async def approve(self, context: TenantContext, proposal_id: str, *, expected_version: int,
                      expected_digest: str, automatic: bool = False) -> dict[str, Any]:
        proposal = await self.registry.get_proposal(context, proposal_id)
        if proposal["candidate_digest"] != expected_digest:
            raise EvolutionConflict("candidate digest mismatch")
        if context.tenant_id in self._revoked:
            raise EvolutionConflict("tenant revoked")
        tier = proposal["target_tier"]
        if tier not in ("tier1", "tier3a") or tier not in self._settings.allowed_tiers:
            raise EvolutionConflict("tier not enabled")
        if tier == "tier3a" and automatic:
            raise EvolutionConflict("tier3a requires manual approval")
        return await self.registry.activate(
            context, proposal_id, expected_version=expected_version,
            max_active_per_tier=self._settings.max_auto_skills_per_workspace, allowed_from={"verified"})

    async def propose_params(self, context: TenantContext, *, trace_id: str, params: dict[str, Any],
                             rationale: str = "") -> dict[str, Any]:
        """Submit a Tier 3a candidate; it can only reach ``verified`` via the external benchmark gate
        and is never auto-approved regardless of mode."""
        if not self.enabled or "tier3a" not in self._settings.allowed_tiers or context.tenant_id in self._revoked:
            raise EvolutionConflict("tier not enabled")
        clean = harness_params.validate_params(params)
        registry = self.registry
        trace = await registry.get_trace(context, trace_id)
        if trace is None:
            raise EvolutionNotFound("trace not found")
        digest = harness_params.params_digest(clean)
        if await registry.is_regretted(context, digest):
            raise EvolutionConflict("identical candidate was previously rejected")
        active = [a for a in await registry.list_artifacts(context, tier="tier3a", active_only=True)
                  if a["target_key"] == harness_params.TARGET_KEY]
        base = active[0] if active else None
        proposal = await registry.create_proposal(
            context, trace_id=trace_id, tier="tier3a", target_key=harness_params.TARGET_KEY,
            signature=trace["failure_signature"], candidate_digest=digest,
            payload={"action": "update" if base else "create", "params": clean,
                     "content": harness_params.canonical(clean)},
            rationale=rationale[:1000], base_artifact_id=base["artifact_id"] if base else None,
            base_digest=base["content_digest"] if base else None, search_tokens=0)
        pid = proposal["proposal_id"]
        proposal = await registry.transition(context, pid, expected_version=proposal["version"],
                                             allowed_from={"draft"}, to="verifying")
        report = None
        if self._benchmark is not None:
            try:
                previous = json.loads(base["content_payload"]) if base else None
                anchors = await registry.eval_anchors(context, self._settings.max_regression_anchors)
                report = await dual_baseline_gate(self._benchmark, clean, previous, anchors)
            except Exception as error:
                logger.warning("evolution benchmark failed error_type=%s", type(error).__name__)
        if report is None:
            return await registry.transition(context, pid, expected_version=proposal["version"],
                                             allowed_from={"verifying"}, to="failed")
        await registry.add_verification(context, pid, {
            "verifier_level": "L1", "replay_runs": report.tasks, "replay_passes": round(report.candidate * report.tasks),
            "regression_total": report.tasks, "regression_passes": round(report.v0 * report.tasks),
            "baseline_tokens_avg": None, "candidate_tokens_avg": None, "break_even_tasks": None,
            "safety_checks": {"dual_baseline": {"candidate": report.candidate, "v0": report.v0,
                                                 "previous": report.previous}},
            "passed": report.passed, "reasons": report.reasons})
        return await registry.transition(context, pid, expected_version=proposal["version"],
                                         allowed_from={"verifying"}, to="verified" if report.passed else "rejected")

    async def reject(self, context: TenantContext, proposal_id: str, *, expected_version: int) -> dict[str, Any]:
        return await self.registry.transition(context, proposal_id, expected_version=expected_version,
                                              allowed_from={"verified", "draft", "verifying"}, to="rejected")

    async def rollback(self, context: TenantContext, artifact_id: str, *, expected_version: int) -> dict[str, Any]:
        return await self.registry.rollback(context, artifact_id, expected_version=expected_version)

    async def revoke(self, tenant_id: str) -> None:
        self._revoked.add(tenant_id)
        for task in list(self._tasks.get(tenant_id, ())):
            task.cancel()
        await asyncio.gather(*self._tasks.pop(tenant_id, ()), return_exceptions=True)

    async def close(self) -> None:
        self._closed = True
        for tenant_id in list(self._tasks):
            await self.revoke(tenant_id)
            self._revoked.discard(tenant_id)
