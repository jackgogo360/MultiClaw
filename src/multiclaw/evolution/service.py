"""EvolutionService: lifecycle owner for tracing, proposals, Tier 2 curation and rollback."""
from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
from typing import Any, Awaitable, Callable

from multiclaw.evolution import harness_params
from multiclaw.evolution.benchmark import BenchmarkRunner, dual_baseline_gate
from multiclaw.evolution.collector import TraceCollector
from multiclaw.evolution.errors import EvolutionConflict, EvolutionNotFound
from multiclaw.evolution.experience import ExperienceHit, ExperienceStore
from multiclaw.evolution.models import TraceRecord
from multiclaw.evolution.proposer import Generate, SkillProposer, unified_diff
from multiclaw.evolution.registry import ArtifactRegistry
from multiclaw.evolution.runners import runner_context
from multiclaw.evolution.sandbox_runner import cleanup_stale_staging, staging_snapshot
from multiclaw.evolution.verifier import EvidenceGate, ReplayRunner
from multiclaw.security.redaction import redact
from multiclaw.tenancy.context import TenantContext

logger = logging.getLogger(__name__)
_JSON_FENCE_RE = re.compile(r"^```(?:json)?\s*\n(.*?)\n```\s*$", re.S | re.I)

REFLECT_PROMPT = """Curate concise runtime experience notes after a completed run with recovery/reflection signals.
Run outcome summary (redacted, JSON): {summary}
Recovered tool failures: {recovered}
Active experiences: {experiences}

Return a JSON array of AT MOST 3 incremental curation operations (or [] if nothing worth storing).
Allowed ops:
- {{"op": "add", "kind": "verified_lesson", "trigger_signature": "<short trigger>", "content": "<concise lesson <=300 chars>", "confidence": 0.6}}
- {{"op": "reinforce", "experience_id": "<id>"}}
- {{"op": "demote", "experience_id": "<id>"}}
- {{"op": "retire", "experience_id": "<id>"}}
Output ONLY valid JSON."""


class EvolutionService:
    def __init__(
        self,
        database: Any,
        settings: Any,
        *,
        proposer: SkillProposer | None = None,
        replay: ReplayRunner | None = None,
        workspace_resolver: Any = None,
        benchmark: BenchmarkRunner | None = None,
        on_artifacts_changed: Callable[[str], Awaitable[Any]] | None = None,
        reflect_generate: Generate | None = None,
        max_run_tokens: int = 0,
    ) -> None:
        self._benchmark = benchmark
        self._database = database
        self._settings = settings
        self._collector = TraceCollector(settings, max_run_tokens=max_run_tokens)
        self.registry = ArtifactRegistry(database)
        self.experiences = ExperienceStore(database)
        self._run_hits: dict[tuple[str, str], list[str]] = {}
        self._run_artifacts: dict[tuple[str, str], list[str]] = {}
        self._run_bundles: dict[tuple[str, str], str] = {}
        self._run_signals: dict[tuple[str, str], list[str]] = {}
        self._proposer = proposer
        self._reflect_generate = reflect_generate
        self._on_artifacts_changed = on_artifacts_changed
        self._gate = EvidenceGate(settings, replay)
        self._workspace_resolver = workspace_resolver
        self._tasks: dict[str, set[asyncio.Task]] = {}
        self._tenant_locks: dict[str, asyncio.Lock] = {}
        self._revoked: set[str] = set()
        self._closed = False

    @property
    def enabled(self) -> bool:
        return bool(self._settings.enabled) and not self._closed

    @property
    def tier2_enabled(self) -> bool:
        return self.enabled and "tier2" in self._settings.allowed_tiers

    def _put_bounded(self, bucket: dict[tuple[str, str], Any], key: tuple[str, str], value: Any) -> None:
        if len(bucket) >= 1000 and key not in bucket:
            bucket.pop(next(iter(bucket)))
        bucket[key] = value

    async def note_run_bundle(self, context: TenantContext, bundle_digest: str) -> None:
        if not self.enabled or context.run_id is None or not bundle_digest:
            return
        self._put_bounded(self._run_bundles, (context.tenant_id, context.run_id), bundle_digest[:80])
        try:
            await self.registry.add_run_links(context, "bundle", [bundle_digest[:80]])
        except Exception as error:
            logger.warning("bundle link record failed error_type=%s", type(error).__name__)

    async def note_artifact_hits(self, context: TenantContext, artifact_ids: list[str]) -> None:
        if not self.enabled or context.run_id is None or not artifact_ids:
            return
        key = (context.tenant_id, context.run_id)
        merged = list(dict.fromkeys([*self._run_artifacts.get(key, ()), *artifact_ids]))
        self._put_bounded(self._run_artifacts, key, merged)
        try:
            await self.registry.add_run_links(context, "artifact", artifact_ids)
        except Exception as error:
            logger.warning("artifact link record failed error_type=%s", type(error).__name__)

    async def note_signal(self, context: TenantContext, signal: str) -> None:
        if not self.enabled or context.run_id is None or not signal:
            return
        key = (context.tenant_id, context.run_id)
        merged = list(dict.fromkeys([*self._run_signals.get(key, ()), signal]))
        self._put_bounded(self._run_signals, key, merged)
        try:
            await self.registry.add_run_links(context, "signal", [signal])
        except Exception as error:
            logger.warning("signal link record failed error_type=%s", type(error).__name__)

    async def on_run_terminal(self, context: TenantContext, outcome_status: str) -> TraceRecord | None:
        """Archive a redacted trace, attribute outcomes and optionally propose/curate. Never raises."""
        if not self.enabled or context.tenant_id in self._revoked:
            return None
        key = (context.tenant_id, context.run_id) if context.run_id else None
        persisted: dict[str, list[str]] = {}
        if context.run_id:
            try:
                persisted = await self.registry.run_links(context, context.run_id)
            except Exception as error:
                logger.warning("run links read failed error_type=%s", type(error).__name__)
        mem_exp = self._run_hits.pop(key, []) if key else []
        mem_art = self._run_artifacts.pop(key, []) if key else []
        mem_bundle = self._run_bundles.pop(key, None) if key else None
        mem_signals = self._run_signals.pop(key, []) if key else []

        experience_ids = list(dict.fromkeys([*mem_exp, *persisted.get("experience", ())]))
        artifact_ids = list(dict.fromkeys([*mem_art, *persisted.get("artifact", ())]))
        signals = list(dict.fromkeys([*mem_signals, *persisted.get("signal", ())]))
        bundle_digest = mem_bundle or (persisted.get("bundle") or [None])[0]

        recovered = await self._credit_and_reflect(
            context,
            outcome_status,
            experience_ids=experience_ids,
            artifact_ids=artifact_ids,
        )
        try:
            async with self._database.write_transaction() as conn:
                trace = await self._collector.collect(
                    conn,
                    context,
                    outcome_status=outcome_status,
                    bundle_digest=bundle_digest,
                    signals=signals,
                )
        except Exception as error:  # observation must never affect the run
            logger.warning("evolution trace failed error_type=%s", type(error).__name__)
            return None

        if trace is not None and self._proposals_allowed() and trace.proposal_eligible:
            self._spawn_task(context, self._safe_propose(context, trace.trace_id))
        if (
            self.tier2_enabled
            and self._reflect_generate is not None
            and self._settings.mode != "observe_only"
            and outcome_status == "completed"
            and context.run_id is not None
            and (recovered or signals or (trace is not None and trace.trigger_kind != "run_failed"))
        ):
            self._spawn_task(context, self._safe_reflect_curate(context, context.run_id, recovered, trace))
        return trace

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
            self._put_bounded(self._run_hits, (context.tenant_id, context.run_id), ids)
            try:
                await self.registry.add_run_links(context, "experience", ids)
            except Exception as error:
                logger.warning("experience link record failed error_type=%s", type(error).__name__)
        try:
            await self.experiences.record_hits(context, ids)
        except Exception as error:
            logger.warning("experience hit record failed error_type=%s", type(error).__name__)

    async def _credit_and_reflect(
        self,
        context: TenantContext,
        outcome_status: str,
        *,
        experience_ids: list[str],
        artifact_ids: list[str],
    ) -> list[tuple[str, str]]:
        """Attribute run outcomes to experiences and evolved artifacts; learn recovered tools."""
        if outcome_status != "cancelled" and artifact_ids:
            try:
                retired = await self.registry.record_outcome(
                    context, artifact_ids, success=(outcome_status == "completed")
                )
                if retired:
                    await self._notify_artifacts_changed(context.tenant_id)
            except Exception as error:
                logger.warning("artifact outcome record failed error_type=%s", type(error).__name__)

        if not self.tier2_enabled or context.run_id is None:
            return []
        recovered: list[tuple[str, str]] = []
        try:
            if experience_ids and outcome_status != "cancelled":
                await self.experiences.record_outcome(
                    context, experience_ids, success=(outcome_status == "completed")
                )
            if outcome_status == "completed":
                recovered = await self.experiences.recovered_tools(context, context.run_id)
                for tool, status in recovered[:2]:
                    await self.experiences.add(
                        context,
                        kind="verified_lesson",
                        trigger_signature=f"tool:{tool}",
                        content=f"Tool {tool} reported {status} before succeeding on a later attempt in a completed run.",
                        evidence_run_id=context.run_id,
                        confidence=0.4,
                    )
        except Exception as error:
            logger.warning("experience reflection failed error_type=%s", type(error).__name__)
        return recovered

    def _proposals_allowed(self) -> bool:
        return (
            self._proposer is not None
            and self._settings.mode != "observe_only"
            and "tier1" in self._settings.allowed_tiers
        )

    def _spawn_task(self, context: TenantContext, coro) -> None:
        task = asyncio.create_task(coro)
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

    async def _safe_reflect_curate(
        self,
        context: TenantContext,
        run_id: str,
        recovered: list[tuple[str, str]],
        trace: TraceRecord | None,
    ) -> None:
        try:
            await self._reflect_curate(context, run_id, recovered, trace)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.warning("evolution reflect curation failed error_type=%s", type(error).__name__)

    async def _reflect_curate(
        self,
        context: TenantContext,
        run_id: str,
        recovered: list[tuple[str, str]],
        trace: TraceRecord | None,
    ) -> None:
        if not self.tier2_enabled or self._reflect_generate is None or context.tenant_id in self._revoked:
            return
        if await self.registry.search_tokens_today(context) >= self._settings.daily_token_budget:
            return
        active = await self.experiences.list(context, status="active", limit=15)
        exp_preview = [
            {
                "experience_id": row["experience_id"],
                "kind": row["kind"],
                "trigger": row["trigger_signature"],
                "content": row["content_redacted"][:160],
                "utility": round(float(row["utility_score"]), 2),
            }
            for row in active[:10]
        ]
        prompt = REFLECT_PROMPT.format(
            summary=json.dumps(redact(trace.summary if trace else {"outcome": "completed"}), ensure_ascii=False)[:1500],
            recovered=json.dumps(recovered[:5], ensure_ascii=False),
            experiences=json.dumps(exp_preview, ensure_ascii=False)[:1500],
        )
        raw = await self._reflect_generate(context, prompt)
        text = str(getattr(raw, "text", raw)).strip()
        fenced = _JSON_FENCE_RE.match(text)
        if fenced:
            text = fenced.group(1).strip()
        try:
            ops = json.loads(text)
        except (ValueError, TypeError):
            return
        if not isinstance(ops, list):
            return
        safe_ops: list[dict[str, Any]] = []
        for op in ops[:3]:
            if not isinstance(op, dict):
                continue
            name = op.get("op")
            if name == "add":
                content = str(op.get("content") or "").strip()
                if not content:
                    continue
                safe_ops.append({
                    "op": "add",
                    "kind": "verified_lesson",
                    "trigger_signature": str(op.get("trigger_signature") or "general")[:80],
                    "content": content[:300],
                    "evidence_run_id": run_id,
                    "confidence": float(op.get("confidence", 0.5)),
                })
            elif name in ("reinforce", "demote", "retire") and isinstance(op.get("experience_id"), str):
                safe_ops.append({"op": name, "experience_id": op["experience_id"]})
        if safe_ops:
            await self.experiences.curate(context, safe_ops)

    async def wait_idle(self) -> None:
        pending = [t for bucket in self._tasks.values() for t in bucket]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def _regret_details(self, context: TenantContext, limit: int = 8) -> tuple[list[str], list[dict[str, Any]]]:
        rejected = await self.registry.list_proposals(context, "rejected", limit)
        keys = [p["target_key"] for p in rejected]
        details: list[dict[str, Any]] = []
        for p in rejected[:5]:
            verifs = await self.registry.verifications(context, p["proposal_id"])
            reasons: list[str] = []
            for v in verifs[-1:]:
                reasons.extend(v["report"].get("reasons", []))
            details.append({"target_key": p["target_key"], "reasons": reasons[:3]})
        return keys, details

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
            regrets, regret_details = await self._regret_details(context)
            tool_hint = str(summary.get("tool_name") or "").lower()
            existing_details = [
                {"name": a["target_key"], "excerpt": a["content_payload"][:240]}
                for a in active[:15]
            ]
            base_hint = next(
                (a["content_payload"] for a in active if tool_hint and tool_hint in a["target_key"].lower()),
                active[0]["content_payload"] if len(active) >= self._settings.max_auto_skills_per_workspace else None,
            )
            consolidate_hint = len(active) >= max(1, self._settings.max_auto_skills_per_workspace - 2)
            candidate = await self._proposer.propose(
                context,
                summary,
                existing=[a["target_key"] for a in active],
                regrets=regrets,
                existing_details=existing_details or None,
                regret_details=regret_details or None,
                base_content=base_hint,
                consolidate_hint=consolidate_hint,
            )
            if candidate is None or context.tenant_id in self._revoked:
                return None
            if await registry.is_regretted(context, candidate.digest):
                return None
            base = next((a for a in active if a["target_key"] == candidate.name), None)
            base_payload = base["content_payload"] if base else None
            diff_text = unified_diff(base_payload, candidate.content, candidate.name)
            proposal = await registry.create_proposal(
                context,
                trace_id=trace_id,
                tier="tier1",
                target_key=candidate.name,
                signature=trace["failure_signature"],
                candidate_digest=candidate.digest,
                payload={
                    "action": "update" if base else "create",
                    "name": candidate.name,
                    "content": candidate.content,
                    "diff": diff_text,
                },
                rationale=json.dumps(summary)[:1000],
                base_artifact_id=base["artifact_id"] if base else None,
                base_digest=base["content_digest"] if base else None,
                search_tokens=candidate.tokens,
            )
            return await self._verify(
                context, proposal, candidate.content, base_payload, source_run_id=trace["run_id"]
            )

    async def _verify(
        self,
        context: TenantContext,
        proposal: dict[str, Any],
        content: str,
        base_content: str | None,
        *,
        source_run_id: str | None = None,
    ) -> dict[str, Any]:
        registry, pid = self.registry, proposal["proposal_id"]
        proposal = await registry.transition(
            context, pid, expected_version=proposal["version"], allowed_from={"draft"}, to="verifying"
        )
        anchors = await registry.eval_anchors(context, self._settings.max_regression_anchors)
        failure_command = None
        if source_run_id:
            for anchor in anchors:
                if anchor.get("source_run_id") == source_run_id:
                    failure_command = anchor.get("verifier_command")
                    break
        report = None
        try:
            with runner_context(
                context=context,
                proposal_id=pid,
                skill_name=proposal["target_key"],
                source_run_id=source_run_id,
                failure_command=failure_command,
            ):
                staging = self._staging(context, pid, proposal["target_key"], content)
                if staging is not None:
                    async with staging:
                        report = await self._gate.verify(
                            content=content,
                            expected_name=proposal["target_key"],
                            base_content=base_content,
                            anchors=anchors,
                            search_tokens=proposal["search_tokens"],
                        )
                else:
                    report = await self._gate.verify(
                        content=content,
                        expected_name=proposal["target_key"],
                        base_content=base_content,
                        anchors=anchors,
                        search_tokens=proposal["search_tokens"],
                    )
        except Exception as error:
            logger.warning("evolution verification failed error_type=%s", type(error).__name__)
        if report is None:
            return await registry.transition(
                context, pid, expected_version=proposal["version"], allowed_from={"verifying"}, to="failed"
            )
        data = report.to_dict()
        await registry.add_verification(context, pid, data)
        if not report.passed:
            return await registry.transition(
                context, pid, expected_version=proposal["version"], allowed_from={"verifying"}, to="rejected"
            )
        proposal = await registry.transition(
            context, pid, expected_version=proposal["version"], allowed_from={"verifying"}, to="verified"
        )
        if self._settings.mode == "auto_tier1" and report.auto_promotable and report.verifier_level == "L2":
            await self.approve(
                context,
                pid,
                expected_version=proposal["version"],
                expected_digest=proposal["candidate_digest"],
                automatic=True,
            )
            proposal = await registry.get_proposal(context, pid)
        return proposal

    def _staging(self, context: TenantContext, proposal_id: str, name: str, content: str):
        """Staging snapshot for replay runners; skipped when no workspace is resolvable."""
        resolver = self._workspace_resolver
        if resolver is None or self._gate._replay is None:
            return None
        workspace = Path(resolver.resolve(context))
        return staging_snapshot(workspace, workspace.parent, proposal_id, name, content)

    async def _notify_artifacts_changed(self, tenant_id: str) -> None:
        if self._on_artifacts_changed is None:
            return
        try:
            await self._on_artifacts_changed(tenant_id)
        except Exception as error:
            logger.warning("runtime invalidation failed error_type=%s", type(error).__name__)

    async def approve(
        self,
        context: TenantContext,
        proposal_id: str,
        *,
        expected_version: int,
        expected_digest: str,
        automatic: bool = False,
    ) -> dict[str, Any]:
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
        artifact = await self.registry.activate(
            context,
            proposal_id,
            expected_version=expected_version,
            max_active_per_tier=self._settings.max_auto_skills_per_workspace,
            allowed_from={"verified"},
        )
        await self._notify_artifacts_changed(context.tenant_id)
        return artifact

    async def propose_params(
        self,
        context: TenantContext,
        *,
        trace_id: str,
        params: dict[str, Any],
        rationale: str = "",
    ) -> dict[str, Any]:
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
        active = [
            a for a in await registry.list_artifacts(context, tier="tier3a", active_only=True)
            if a["target_key"] == harness_params.TARGET_KEY
        ]
        base = active[0] if active else None
        canonical_content = harness_params.canonical(clean)
        diff_text = unified_diff(base["content_payload"] if base else None, canonical_content, harness_params.TARGET_KEY)
        proposal = await registry.create_proposal(
            context,
            trace_id=trace_id,
            tier="tier3a",
            target_key=harness_params.TARGET_KEY,
            signature=trace["failure_signature"],
            candidate_digest=digest,
            payload={
                "action": "update" if base else "create",
                "params": clean,
                "content": canonical_content,
                "diff": diff_text,
            },
            rationale=rationale[:1000],
            base_artifact_id=base["artifact_id"] if base else None,
            base_digest=base["content_digest"] if base else None,
            search_tokens=0,
        )
        pid = proposal["proposal_id"]
        proposal = await registry.transition(
            context, pid, expected_version=proposal["version"], allowed_from={"draft"}, to="verifying"
        )
        report = None
        if self._benchmark is not None:
            try:
                previous = json.loads(base["content_payload"]) if base else None
                anchors = await registry.eval_anchors(context, self._settings.max_regression_anchors)
                with runner_context(
                    context=context,
                    proposal_id=pid,
                    skill_name=harness_params.TARGET_KEY,
                    source_run_id=trace["run_id"],
                ):
                    report = await dual_baseline_gate(self._benchmark, clean, previous, anchors)
            except Exception as error:
                logger.warning("evolution benchmark failed error_type=%s", type(error).__name__)
        if report is None:
            return await registry.transition(
                context, pid, expected_version=proposal["version"], allowed_from={"verifying"}, to="failed"
            )
        await registry.add_verification(
            context,
            pid,
            {
                "verifier_level": "L1",
                "replay_runs": report.tasks,
                "replay_passes": round(report.candidate * report.tasks),
                "regression_total": report.tasks,
                "regression_passes": round(report.v0 * report.tasks),
                "baseline_tokens_avg": None,
                "candidate_tokens_avg": None,
                "break_even_tasks": None,
                "safety_checks": {
                    "dual_baseline": {"candidate": report.candidate, "v0": report.v0, "previous": report.previous}
                },
                "passed": report.passed,
                "reasons": report.reasons,
            },
        )
        return await registry.transition(
            context,
            pid,
            expected_version=proposal["version"],
            allowed_from={"verifying"},
            to="verified" if report.passed else "rejected",
        )

    async def reject(self, context: TenantContext, proposal_id: str, *, expected_version: int) -> dict[str, Any]:
        return await self.registry.transition(
            context,
            proposal_id,
            expected_version=expected_version,
            allowed_from={"verified", "draft", "verifying"},
            to="rejected",
        )

    async def rollback(self, context: TenantContext, artifact_id: str, *, expected_version: int) -> dict[str, Any]:
        result = await self.registry.rollback(context, artifact_id, expected_version=expected_version)
        await self._notify_artifacts_changed(context.tenant_id)
        return result

    async def recover_stale(self, *, older_than_ms: int = 3_600_000) -> dict[str, int]:
        """Fail abandoned verifying/draft proposals, prune stale Tier 2 entries and remove leftover staging dirs."""
        failed = await self.registry.fail_stale_proposals(older_than_ms=older_than_ms)
        pruned = await self.experiences.prune_all_stale() if self.tier2_enabled else 0
        removed_staging = 0
        base = getattr(self._workspace_resolver, "root", None)
        if base is not None:
            removed_staging = await asyncio.to_thread(
                cleanup_stale_staging, Path(base), older_than_seconds=older_than_ms / 1000.0
            )
        return {
            "failed_proposals": failed,
            "pruned_experiences": pruned,
            "removed_staging": removed_staging,
        }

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
