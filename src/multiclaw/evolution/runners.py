"""External sandbox-backed ReplayRunner and BenchmarkRunner for the Evolution TCB."""
from __future__ import annotations

import logging
import re
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from multiclaw.events import EventBus
from multiclaw.evolution.benchmark import BenchmarkResult
from multiclaw.evolution.errors import EvolutionConflict
from multiclaw.evolution.sandbox_runner import staging_snapshot
from multiclaw.evolution.verifier import ReplayOutcome
from multiclaw.governance.sandbox.manager import SandboxManager
from multiclaw.governance.sandbox.models import SandboxExecRequest
from multiclaw.governance.sandbox.runner import SandboxProcessRunner
from multiclaw.tenancy.context import TenantContext

logger = logging.getLogger(__name__)

_FORBIDDEN_COMMAND_PATTERNS = (
    (re.compile(r"https?://", re.I), "network URL"),
    (re.compile(r"\b(curl|wget|nc|ncat|scp|sudo)\b", re.I), "network or privileged command"),
    (re.compile(r"(^|[\s/])\.env\b|\.ssh|/etc/(passwd|shadow)|id_rsa", re.I), "sensitive path"),
    (re.compile(r"rm\s+-rf|base64\s+(-d|--decode)|eval\s*\(", re.I), "destructive or obfuscated command"),
)
MAX_VERIFIER_COMMAND_LEN = 500


@dataclass(frozen=True)
class RunnerContext:
    context: TenantContext
    proposal_id: str
    skill_name: str
    source_run_id: str | None = None
    failure_command: str | None = None


_RUNNER_CTX: ContextVar[RunnerContext | None] = ContextVar("evolution_runner_ctx", default=None)


@contextmanager
def runner_context(
    *,
    context: TenantContext,
    proposal_id: str,
    skill_name: str,
    source_run_id: str | None = None,
    failure_command: str | None = None,
):
    token = _RUNNER_CTX.set(
        RunnerContext(
            context=context,
            proposal_id=proposal_id,
            skill_name=skill_name,
            source_run_id=source_run_id,
            failure_command=failure_command,
        )
    )
    try:
        yield
    finally:
        _RUNNER_CTX.reset(token)


def validate_verifier_command(command: str) -> str:
    """Reject empty, overlong or unsafe verifier commands before persistence or execution."""
    cleaned = command.strip()
    if not cleaned or len(cleaned) > MAX_VERIFIER_COMMAND_LEN:
        raise EvolutionConflict(f"verifier_command must be 1..{MAX_VERIFIER_COMMAND_LEN} characters")
    if "\n" in cleaned or "\r" in cleaned or "\x00" in cleaned:
        raise EvolutionConflict("verifier_command must be a single line")
    for pattern, label in _FORBIDDEN_COMMAND_PATTERNS:
        if pattern.search(cleaned):
            raise EvolutionConflict(f"forbidden verifier_command: {label}")
    return cleaned


SandboxFactory = Callable[[Path, EventBus], Any]


def _default_sandbox_factory(settings: Any) -> SandboxFactory:
    def create(workspace_root: Path, event_bus: EventBus) -> SandboxManager:
        return SandboxManager.create(
            settings=settings.governance.sandbox,
            debug=settings.app.debug,
            workspace_root=workspace_root,
            event_bus=event_bus,
            runner=SandboxProcessRunner(),
        )

    return create


async def _run_in_sandbox(
    *,
    settings: Any,
    workspace_resolver: Any,
    sandbox_factory: SandboxFactory,
    context: TenantContext,
    snap_id: str,
    skill_name: str,
    skill_content: str | None,
    command: str,
    timeout_seconds: float,
) -> tuple[bool, bool]:
    """Execute ``command`` inside an isolated staging snapshot + SandboxManager.

    Returns ``(passed, hard)``. ``hard`` is False when the workspace or sandbox backend
    cannot execute reliably so the EvidenceGate never misclassifies an unrun check.
    """
    try:
        validated = validate_verifier_command(command)
    except EvolutionConflict:
        return False, False
    try:
        workspace_root = Path(workspace_resolver.resolve(context))
    except Exception:
        return False, False
    if not workspace_root.is_dir():
        return False, False

    profile = settings.governance.sandbox.profiles.shell
    try:
        async with staging_snapshot(workspace_root, workspace_root.parent, snap_id, skill_name, skill_content) as staged:
            controller = sandbox_factory(staged, EventBus())
            try:
                controller.initialize()
                controller.finalize_readiness()
                if not controller.is_profile_ready(profile):
                    return False, False
                request = SandboxExecRequest(
                    tool_name="evolution_verify",
                    profile_name=profile,
                    mode="shell_string",
                    command=validated,
                    workspace_root=staged,
                    cwd=staged,
                    timeout_seconds=timeout_seconds,
                    network_mode="disabled",
                )
                result = await controller.run(request)
                return result.exit_code == 0 and not result.timed_out, True
            finally:
                try:
                    controller.close()
                except Exception:
                    pass
    except Exception as error:
        logger.warning("evolution sandbox execution failed error_type=%s", type(error).__name__)
        return False, False


class SandboxReplayRunner:
    """ReplayRunner that executes anchor/failure verifier commands inside SandboxManager."""

    def __init__(
        self,
        settings: Any,
        workspace_resolver: Any,
        *,
        sandbox_factory: SandboxFactory | None = None,
        timeout_seconds: float = 30.0,
    ) -> None:
        self._settings = settings
        self._workspace_resolver = workspace_resolver
        self._sandbox_factory = sandbox_factory or _default_sandbox_factory(settings)
        self._timeout_seconds = timeout_seconds

    async def replay_failure(self, candidate: str | None, *, repeats: int) -> ReplayOutcome:
        ctx = _RUNNER_CTX.get()
        if ctx is None or not ctx.failure_command or repeats < 1:
            return ReplayOutcome(runs=0, passes=0, tokens_avg=0.0, hard=False)
        passes = 0
        all_hard = True
        for idx in range(repeats):
            snap_id = f"{ctx.proposal_id}-fail-{idx}-{uuid4().hex[:8]}"
            ok, hard = await _run_in_sandbox(
                settings=self._settings,
                workspace_resolver=self._workspace_resolver,
                sandbox_factory=self._sandbox_factory,
                context=ctx.context,
                snap_id=snap_id,
                skill_name=ctx.skill_name,
                skill_content=candidate,
                command=ctx.failure_command,
                timeout_seconds=self._timeout_seconds,
            )
            all_hard = all_hard and hard
            if ok and hard:
                passes += 1
        return ReplayOutcome(runs=repeats, passes=passes, tokens_avg=0.0, hard=all_hard)

    async def replay_anchor(self, candidate: str | None, anchor: dict[str, Any]) -> ReplayOutcome:
        ctx = _RUNNER_CTX.get()
        command = str(anchor.get("verifier_command") or "").strip()
        if ctx is None or not command:
            return ReplayOutcome(runs=0, passes=0, tokens_avg=0.0, hard=False)
        snap_id = f"{ctx.proposal_id}-anc-{uuid4().hex[:8]}"
        ok, hard = await _run_in_sandbox(
            settings=self._settings,
            workspace_resolver=self._workspace_resolver,
            sandbox_factory=self._sandbox_factory,
            context=ctx.context,
            snap_id=snap_id,
            skill_name=ctx.skill_name,
            skill_content=candidate,
            command=command,
            timeout_seconds=self._timeout_seconds,
        )
        return ReplayOutcome(runs=1, passes=1 if (ok and hard) else 0, tokens_avg=0.0, hard=hard)


class SandboxBenchmarkRunner:
    """BenchmarkRunner that scores active workspace anchors inside SandboxManager.

    Note: shell ``verifier_command`` anchors verify deterministic workspace health cleanly,
    whereas agent-loop harness parameters only change behavior during full LLM loop runs.
    """

    def __init__(
        self,
        settings: Any,
        workspace_resolver: Any,
        *,
        sandbox_factory: SandboxFactory | None = None,
        timeout_seconds: float = 30.0,
    ) -> None:
        self._settings = settings
        self._workspace_resolver = workspace_resolver
        self._sandbox_factory = sandbox_factory or _default_sandbox_factory(settings)
        self._timeout_seconds = timeout_seconds

    async def evaluate(self, params: dict[str, int] | None, *, anchors: list[dict[str, Any]]) -> BenchmarkResult:
        del params
        ctx = _RUNNER_CTX.get()
        if ctx is None or not anchors:
            return BenchmarkResult(score=0.0, tasks=0, tokens_avg=0.0)
        tasks = 0
        passes = 0
        for anchor in anchors:
            command = str(anchor.get("verifier_command") or "").strip()
            if not command:
                continue
            snap_id = f"{ctx.proposal_id}-bench-{uuid4().hex[:8]}"
            ok, hard = await _run_in_sandbox(
                settings=self._settings,
                workspace_resolver=self._workspace_resolver,
                sandbox_factory=self._sandbox_factory,
                context=ctx.context,
                snap_id=snap_id,
                skill_name=ctx.skill_name,
                skill_content=None,
                command=command,
                timeout_seconds=self._timeout_seconds,
            )
            if hard:
                tasks += 1
                if ok:
                    passes += 1
        return BenchmarkResult(score=(passes / tasks) if tasks else 0.0, tasks=tasks, tokens_avg=0.0)
