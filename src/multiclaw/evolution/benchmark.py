"""External benchmark interface and the dual-baseline gate for Tier 3a candidates.

The runner is an injected, external component (TCB): it executes held-out tasks inside the
sandbox layer and returns a score. The proposer never supplies or influences scores.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class BenchmarkResult:
    score: float  # fraction of held-out tasks passed, 0..1
    tasks: int
    tokens_avg: float = 0.0


class BenchmarkRunner(Protocol):
    async def evaluate(self, params: dict[str, int] | None, *, anchors: list[dict[str, Any]]) -> BenchmarkResult:
        """Score a parameter set; ``None`` means the shipped defaults (v0)."""


@dataclass
class DualBaselineReport:
    passed: bool
    candidate: float
    v0: float
    previous: float | None
    tasks: int
    reasons: list[str] = field(default_factory=list)


async def dual_baseline_gate(runner: BenchmarkRunner, candidate: dict[str, int],
                             previous: dict[str, int] | None, anchors: list[dict[str, Any]],
                             *, min_tasks: int = 3) -> DualBaselineReport:
    """Candidate must be >= v0 (defaults) AND not worse than the currently active version."""
    cand = await runner.evaluate(candidate, anchors=anchors)
    v0 = await runner.evaluate(None, anchors=anchors)
    prev = await runner.evaluate(previous, anchors=anchors) if previous else None
    reasons: list[str] = []
    if min(cand.tasks, v0.tasks) < min_tasks:
        reasons.append(f"too few held-out tasks (< {min_tasks})")
    if cand.score < v0.score:
        reasons.append("candidate scores below shipped defaults (v0)")
    if prev is not None and cand.score < prev.score:
        reasons.append("candidate scores below the active version")
    return DualBaselineReport(not reasons, cand.score, v0.score, prev.score if prev else None,
                              cand.tasks, reasons)
