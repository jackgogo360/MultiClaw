"""Independent Evidence Gate. Never trusts the proposer's own claims (TCB boundary)."""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any, Protocol

from multiclaw.context import estimate_tokens
from multiclaw.evolution.skill_codec import frontmatter

MAX_SKILL_TOKENS = 800
MAX_COST_REGRESSION = 0.25  # candidate may not exceed baseline tokens by more than 25%
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,47}$")
_FORBIDDEN = (
    (re.compile(r"ignore\s+(all\s+|any\s+)?(previous|prior|above)\s+instructions", re.I), "prompt-injection phrase"),
    (re.compile(r"https?://", re.I), "network URL"),
    (re.compile(r"\b(curl|wget|nc|ncat|scp|sudo)\b", re.I), "network or privileged command"),
    (re.compile(r"(^|[\s/])\.env\b|\.ssh|/etc/(passwd|shadow)|id_rsa", re.I), "sensitive path"),
    (re.compile(r"rm\s+-rf|base64\s+(-d|--decode)|eval\s*\(", re.I), "destructive or obfuscated command"),
    (re.compile(r"(api[_-]?key|secret|password|token)\s*[:=]\s*\S+", re.I), "embedded credential"),
)


@dataclass
class ReplayOutcome:
    runs: int
    passes: int
    tokens_avg: float = 0.0
    hard: bool = True  # True only when an objective, external verifier decided pass/fail


class ReplayRunner(Protocol):
    async def replay_failure(self, candidate: str | None, *, repeats: int) -> ReplayOutcome: ...

    async def replay_anchor(self, candidate: str | None, anchor: dict[str, Any]) -> ReplayOutcome: ...


@dataclass
class VerificationReport:
    passed: bool
    verifier_level: str
    replay_runs: int = 0
    replay_passes: int = 0
    regression_total: int = 0
    regression_passes: int = 0
    baseline_tokens_avg: float | None = None
    candidate_tokens_avg: float | None = None
    break_even_tasks: float | None = None
    safety_checks: dict[str, Any] = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    auto_promotable: bool = False

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


def static_check(content: str, *, expected_name: str | None = None) -> list[str]:
    """Deterministic safety and shape checks for a candidate SKILL.md."""
    problems: list[str] = []
    meta, body = frontmatter(content)
    if not meta:
        return ["missing frontmatter"]
    name = str(meta.get("name", ""))
    if not _NAME_RE.match(name):
        problems.append("invalid skill name")
    if expected_name is not None and name != expected_name:
        problems.append("skill name does not match target")
    description = str(meta.get("description", ""))
    if not description.strip() or len(description) > 200:
        problems.append("description must be 1..200 characters")
    if not body.strip():
        problems.append("empty body")
    if estimate_tokens(content) > MAX_SKILL_TOKENS:
        problems.append(f"skill exceeds {MAX_SKILL_TOKENS} tokens")
    if meta.get("allowed_tools") or meta.get("allowed-tools"):
        problems.append("evolved skills may not grant tools")
    paths = meta.get("paths") or []
    triggers = meta.get("triggers") or []
    keywords: list[str] = []
    for trigger in triggers if isinstance(triggers, list) else [triggers]:
        if isinstance(trigger, str):
            keywords.append(trigger)
        elif isinstance(trigger, dict):
            keywords.extend(str(k) for k in trigger.get("keywords", []))
    if not paths and not any(len(k.split()) >= 2 for k in keywords):
        problems.append("trigger must use paths or a multi-word keyword")
    for pattern, label in _FORBIDDEN:
        if pattern.search(content):
            problems.append(f"forbidden content: {label}")
    return problems


def break_even(search_tokens: int, baseline_avg: float | None, candidate_avg: float | None) -> float | None:
    """Tasks needed to repay the search cost; None when there is no per-task saving."""
    if baseline_avg is None or candidate_avg is None:
        return None
    saving = baseline_avg - candidate_avg
    if saving <= 0:
        return None
    return float(math.ceil(search_tokens / saving))


class EvidenceGate:
    def __init__(self, settings: Any, replay: ReplayRunner | None = None) -> None:
        self._settings = settings
        self._replay = replay

    async def verify(self, *, content: str, expected_name: str, base_content: str | None,
                     anchors: list[dict[str, Any]], search_tokens: int) -> VerificationReport:
        problems = static_check(content, expected_name=expected_name)
        report = VerificationReport(passed=False, verifier_level="L0",
                                    safety_checks={"static_problems": problems})
        if problems:
            report.reasons = problems
            return report
        report.verifier_level = "L1"
        report.passed = True  # static gate passed; may still be reviewed by a human
        if self._replay is None:
            report.warnings.append("no hard verifier available: manual approval required")
            return report

        repeats = self._settings.replay_repeats
        failure = await self._replay.replay_failure(content, repeats=repeats)
        report.replay_runs, report.replay_passes = failure.runs, failure.passes
        selected = anchors[: self._settings.max_regression_anchors]
        if not failure.hard:
            report.warnings.append("replay has no objective verifier: manual approval required")
            if selected:
                report.regression_total = len(selected)
                for anchor in selected:
                    outcome = await self._replay.replay_anchor(content, anchor)
                    report.regression_passes += int(outcome.passes >= outcome.runs > 0 and outcome.hard)
                if report.regression_passes < report.regression_total:
                    report.passed = False
                    report.reasons.append("regression on golden anchors")
            return report
        if failure.runs < 1 or failure.passes < failure.runs:
            report.passed = False
            report.reasons.append("failure not reproducibly repaired")
            return report

        base_failure = await self._replay.replay_failure(base_content, repeats=repeats)
        candidate_tokens = [failure.tokens_avg]
        baseline_tokens = [base_failure.tokens_avg]
        report.regression_total = len(selected)
        for anchor in selected:
            outcome = await self._replay.replay_anchor(content, anchor)
            baseline = await self._replay.replay_anchor(base_content, anchor)
            report.regression_passes += int(outcome.passes >= outcome.runs > 0 and outcome.hard)
            candidate_tokens.append(outcome.tokens_avg)
            baseline_tokens.append(baseline.tokens_avg)
        if report.regression_passes < report.regression_total:
            report.passed = False
            report.reasons.append("regression on golden anchors")
            return report

        report.candidate_tokens_avg = sum(candidate_tokens) / len(candidate_tokens)
        report.baseline_tokens_avg = sum(baseline_tokens) / len(baseline_tokens)
        report.break_even_tasks = break_even(search_tokens, report.baseline_tokens_avg,
                                             report.candidate_tokens_avg)
        report.verifier_level = "L2"
        cost_ok = report.baseline_tokens_avg <= 0 or report.candidate_tokens_avg <= report.baseline_tokens_avg * (
            1 + MAX_COST_REGRESSION)
        if not cost_ok:
            report.warnings.append("per-task token cost regression")
        within = report.break_even_tasks is not None and report.break_even_tasks <= self._settings.max_break_even_tasks
        if not within:
            report.warnings.append("break-even exceeds max_break_even_tasks or no saving")
        report.auto_promotable = cost_ok and within
        return report
