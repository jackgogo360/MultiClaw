import inspect
import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import ValidationError

from multiclaw.agent.context import ContextBuilder, ContextRequest
from multiclaw.agent.models import Observation, ObservationType
from multiclaw.agent.resilience import ResilienceAction, ResilienceController
from multiclaw.agent.tool_batch import ToolBatchExecutor, ToolCallOutcome, ToolCallSpec
from multiclaw.agent.toolcall import ToolCallAgent
from multiclaw.config import Settings
from multiclaw.events import AgentState, EventBus, EventRouter
from multiclaw.llm import LLMResponse, ModelRouter
from multiclaw.memory import MemoryEntry, MemoryProtocol
from multiclaw.planner import PlanStepCompletion
from multiclaw.planner.models import PlanCancellationRequested, PlanStepExecutionRequest
from multiclaw.skills import SkillManager
from multiclaw.tenancy.context import TenantContext
from multiclaw.tools import CoreToolScheduler, ToolRegistry
from multiclaw.tools.base import ToolStatus
from multiclaw.workflow.continuation import (
    ContinuationOutcome,
    ContinuationState,
    PersistedToolResult,
    WorkflowContinuationService,
)
from multiclaw.workflow.coordinator import WorkflowCoordinator
from multiclaw.workflow.models import RunLease, RunLeaseHandle

logger = logging.getLogger(__name__)
DSML_TOOLCALL_PATTERN = re.compile(
    r"<｜｜DSML｜｜tool_calls>.*?</｜｜DSML｜｜tool_calls>",
    re.DOTALL,
)
DSML_TAG_PATTERN = re.compile(r"</?｜｜DSML｜｜[^>]*>")
FINAL_SUMMARY_PLAIN_TEXT_PROMPT = (
    "You have reached the tool limit. "
    "Do not call any tools. "
    "Do not output DSML, XML, HTML, or any tool-call tags. "
    "Using only the information already gathered in the conversation, "
    "answer directly in plain Markdown for the user."
)
REFLECTION_PROMPT = (
    "Runtime reflection required. The previous approach made no progress: {reason}. "
    "Explain the likely root cause in at most 120 words and choose materially different "
    "tools or parameters. Do not call tools in this reflection."
)


def _build_assistant_tool_calls_msg(
    calls: list[dict[str, Any]],
    reasoning_content: str = "",
    *,
    reasoning_blocks: list[dict[str, Any]] | None = None,
) -> dict:
    msg: dict = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": tc["id"] or f"call_{i}",
                "type": "function",
                "function": {
                    "name": tc["name"],
                    "arguments": json.dumps(tc["arguments"], ensure_ascii=False),
                },
            }
            for i, tc in enumerate(calls)
        ],
    }
    if reasoning_content:
        msg["reasoning_content"] = reasoning_content
    if reasoning_blocks:
        msg["reasoning_blocks"] = reasoning_blocks
    return msg


def _extract_image_ref(data: Any) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        return None
    ref = data.get("image_ref")
    if (
        isinstance(ref, dict)
        and ref.get("type") == "image_ref"
        and isinstance(ref.get("path"), str)
    ):
        return dict(ref)
    return None


def _build_tool_result_msg(
    tool_call_id: str,
    content: str,
    *,
    image_ref: dict[str, Any] | None = None,
) -> dict:
    if image_ref is not None:
        return {
            "role": "tool",
            "tool_call_id": tool_call_id,
            "content": [
                {"type": "text", "text": content},
                image_ref,
            ],
        }
    return {"role": "tool", "tool_call_id": tool_call_id, "content": content}


class MultiClawAgent(ToolCallAgent):
    def __init__(
        self,
        settings: Settings,
        router: ModelRouter,
        registry: ToolRegistry,
        scheduler: CoreToolScheduler,
        memory: MemoryProtocol,
        event_bus: EventBus,
        planner=None,
        event_router: EventRouter | None = None,
        skill_manager: SkillManager | None = None,
        knowledge_retriever: Callable[[TenantContext, str, int], Awaitable[list[MemoryEntry]]] | None = None,
    ) -> None:
        super().__init__(
            settings=settings,
            router=router,
            registry=registry,
            scheduler=scheduler,
            memory=memory,
            event_bus=event_bus,
            event_router=event_router,
        )
        # ``planner`` is retained as a deprecated constructor argument for
        # callers that still build agents directly; planning is routed by the
        # API/runtime policy and never by this execution agent.
        self.context_builder = ContextBuilder(
            memory=memory,
            recent_turns=settings.memory.recent_turns,
            context_history_ratio=settings.memory.context_history_ratio,
            include_legacy_memory=settings.memory.include_legacy_memory_in_retrieval,
            progressive_enabled=settings.memory.progressive_context_enabled,
            response_reserve_tokens=settings.memory.context_response_reserve_tokens,
            l1_ratio=settings.memory.context_l1_ratio,
            knowledge_retriever=knowledge_retriever,
        )
        self.skill_manager = skill_manager or SkillManager()
        self.evolution_tracker: Any | None = None
        self.tool_batch_executor = ToolBatchExecutor(
            registry=registry,
            scheduler=scheduler,
            max_concurrency=settings.tools.parallel_max_concurrency,
            enabled=settings.tools.parallel_read_only_enabled,
        )

    def _effective_system_prompt(self) -> str:
        prompt = self.settings.agent.system_prompt
        cu = getattr(getattr(self.settings, "tools", None), "computer_use", None)
        if getattr(cu, "enabled", False):
            from multiclaw.computer.models import UNTRUSTED_PAGE_NOTICE

            if UNTRUSTED_PAGE_NOTICE not in prompt:
                return f"{prompt}\n\n{UNTRUSTED_PAGE_NOTICE}"
        return prompt

    def _evolution(self) -> Any | None:
        return getattr(self, "evolution_tracker", None) or getattr(
            getattr(self, "context_builder", None), "experience_provider", None
        )

    def _workspace_rel_paths(self, normalized_calls: list[dict[str, Any]]) -> list[str]:
        disc = getattr(self.skill_manager, "_discovery", None)
        root = getattr(disc, "_project_root", None) or getattr(disc, "project_root", None)
        root_resolved = Path(root).resolve() if root is not None else None
        out: list[str] = []
        for call in normalized_calls:
            raw_args = call.get("arguments")
            if isinstance(raw_args, str):
                try:
                    raw_args = json.loads(raw_args)
                except (ValueError, TypeError):
                    continue
            if not isinstance(raw_args, dict):
                continue
            for key in ("path", "file_path", "target_file", "cwd"):
                value = raw_args.get(key)
                if not isinstance(value, str) or not value.strip():
                    continue
                candidate = Path(value.strip())
                if candidate.is_absolute() and root_resolved is not None:
                    try:
                        rel = candidate.resolve().relative_to(root_resolved).as_posix()
                    except ValueError:
                        continue
                else:
                    rel = value.strip().lstrip("./") or "."
                if rel not in out:
                    out.append(rel)
        return out

    async def _note_evolution_start(self, context: TenantContext) -> None:
        tracker = self._evolution()
        if tracker is None or not context.run_id:
            return
        digest = getattr(self.skill_manager, "evolution_bundle_digest", None)
        if digest and hasattr(tracker, "note_run_bundle"):
            try:
                await tracker.note_run_bundle(context, digest)
            except Exception:
                pass
        await self._record_active_evolved_skills(context)

    async def _record_active_evolved_skills(self, context: TenantContext) -> None:
        tracker = self._evolution()
        if tracker is None or not context.run_id or not hasattr(tracker, "note_artifact_hits"):
            return
        id_map = getattr(self.skill_manager, "evolution_artifact_ids", None) or {}
        if not id_map:
            return
        ids = [id_map[s.name] for s in self.skill_manager.active_skills if s.name in id_map]
        if ids:
            try:
                await tracker.note_artifact_hits(context, ids)
            except Exception:
                pass

    async def _after_tool_calls_evolution(
        self,
        context: TenantContext,
        normalized_calls: list[dict[str, Any]],
        messages: list[dict[str, Any]],
        seen_skills: set[str],
        *,
        blocked_skills: set[str] | None = None,
    ) -> list[str]:
        paths = self._workspace_rel_paths(normalized_calls)
        if not paths:
            return []
        newly = self.skill_manager.process_files(paths)
        activated_names: list[str] = []
        for skill in newly:
            if blocked_skills and skill.name in blocked_skills:
                continue
            if skill.name not in seen_skills:
                seen_skills.add(skill.name)
                if skill.body:
                    messages.append({"role": "system", "content": skill.format_instructions()})
                activated_names.append(skill.name)
        if newly:
            await self._record_active_evolved_skills(context)
        return activated_names

    async def _note_evolution_signal(self, context: TenantContext, signal: str) -> None:
        tracker = self._evolution()
        if tracker is None or not context.run_id or not hasattr(tracker, "note_signal"):
            return
        try:
            await tracker.note_signal(context, signal)
        except Exception:
            pass

    def _build_resilience_controller(self) -> ResilienceController | None:
        if not self.settings.agent.resilience_enabled:
            return None
        return ResilienceController(
            repeat_limit=self.settings.agent.no_progress_repeat_limit,
            max_reflections=self.settings.agent.reflection_max_attempts,
        )

    async def _generate_reflection(
        self,
        messages: list[dict[str, Any]],
        reason: str,
        *,
        before_model: Callable[[], Awaitable[None]] | None = None,
    ) -> str:
        if before_model is not None:
            await before_model()
        prompt = REFLECTION_PROMPT.format(reason=reason)
        response = await self.router.completion(
            model=self.settings.llm.default_model,
            messages=[*messages, {"role": "system", "content": prompt}],
            tools=None,
        )
        reflection = response.content.strip()
        return reflection or "Use a materially different approach."

    async def _attempt_reflection(
        self,
        messages: list[dict[str, Any]],
        reason: str,
        *,
        before_model: Callable[[], Awaitable[None]] | None = None,
    ) -> str | None:
        try:
            reflection = await self._generate_reflection(
                messages, reason, before_model=before_model
            )
        except PlanCancellationRequested:
            raise
        except Exception:
            logger.exception("reflection generation failed")
            return None
        return reflection

    @staticmethod
    def _normalize_tool_calls(calls: list[Any]) -> list[dict[str, Any]]:
        normalized: list[dict[str, Any]] = []
        for i, call in enumerate(calls):
            if hasattr(call, "name") and hasattr(call, "arguments"):
                call_id = getattr(call, "id", "") or f"call_{i}"
                name = call.name
                arguments = call.arguments
            else:
                call_id = call.get("id") or f"call_{i}"
                name = call["name"]
                arguments = call["arguments"]
            normalized.append(
                {
                    "id": call_id,
                    "name": name,
                    "arguments": arguments,
                }
            )
        return normalized

    @staticmethod
    def _build_reflection_feedback_msg(reflection: str) -> dict[str, str]:
        return {
            "role": "system",
            "content": f"Runtime reflection feedback: {reflection}",
        }

    def _require_tool_batch_executor(self) -> ToolBatchExecutor:
        executor = getattr(self, "tool_batch_executor", None)
        if executor is None:
            raise RuntimeError("tool_batch_executor is not initialized")
        return executor

    async def _build_context_with_report(self, request: ContextRequest):
        result = await self.context_builder.build_with_report(request)
        logger.info(
            "context_budget used=%s dropped=%s limit=%d reserve=%d",
            result.report.used_tokens_by_level,
            result.report.dropped_by_level,
            result.report.limit_tokens,
            result.report.reserved_response_tokens,
        )
        return result.messages, result.report

    async def _build_context(self, request: ContextRequest) -> list[dict[str, Any]]:
        messages, _ = await self._build_context_with_report(request)
        return messages

    @staticmethod
    def _build_tool_call_specs(calls: list[dict[str, Any]]) -> list[ToolCallSpec]:
        return [
            ToolCallSpec(
                call_id=call["id"],
                name=call["name"],
                arguments=call["arguments"],
            )
            for call in calls
        ]

    async def _execute_tool_batch(
        self,
        calls: list[dict[str, Any]],
        *,
        context: TenantContext | None = None,
        run_lease_handle: RunLeaseHandle | None = None,
    ) -> list[ToolCallOutcome]:
        if not calls:
            return []
        from multiclaw.computer.models import computer_execution_context

        await self.transition(AgentState.ACTING, context=context)
        before_dispatch = None
        if context is not None and context.run_id is not None:
            before_dispatch = lambda: self._raise_if_cancel_requested(context)
        with computer_execution_context(context):
            return await self._require_tool_batch_executor().execute(
                self._build_tool_call_specs(calls),
                context=context,
                run_lease_handle=run_lease_handle,
                before_dispatch=before_dispatch,
            )

    async def _raise_if_cancel_requested(self, context: TenantContext) -> None:
        from multiclaw.runtime.inference import current_inference_budget
        from multiclaw.runtime.run_control import check_cancel

        await check_cancel(context)
        budget = current_inference_budget()
        if budget is not None:
            budget.check()
        database = getattr(getattr(self, "scheduler", None), "database", None)
        if context.run_id is None or database is None:
            return
        await WorkflowCoordinator(
            database, settings=self.settings
        ).raise_if_cancel_requested(context)

    async def run_plan_step(
        self,
        request: PlanStepExecutionRequest,
        *,
        run_lease_handle: RunLeaseHandle,
        workflow_continuation: WorkflowContinuationService,
        recovered_tool_result: PersistedToolResult | None = None,
        recovered_tool_input_json: str | None = None,
    ) -> PlanStepCompletion | ContinuationOutcome:
        del workflow_continuation
        step_context = {
            "objective": request.plan.current.objective,
            "constraints": list(request.plan.current.constraints),
            "step": {
                "logical_step_key": request.step.logical_step_key,
                "title": request.step.title,
                "description": request.step.description,
                "expected_outcome": request.step.expected_outcome,
            },
            "dependencies": [
                result.public_context() for result in request.dependency_results
            ],
            "attempt": request.step_run.attempt,
            "remaining_attempts": request.step.max_attempts - request.step_run.attempt,
        }
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": self._effective_system_prompt()},
            {
                "role": "system",
                "content": (
                    "Execute exactly one Plan step and finish with complete_plan_step."
                ),
            },
            {
                "role": "user",
                "content": json.dumps(
                    step_context,
                    sort_keys=True,
                    ensure_ascii=False,
                ),
            },
        ]
        seen_skills = {name for name, _ in self.skill_manager.get_active_skill_prompts()}
        await self._note_evolution_start(request.context)
        messages.extend(
            {"role": "system", "content": prompt}
            for _, prompt in self.skill_manager.get_active_skill_prompts()
        )
        if (recovered_tool_result is None) != (recovered_tool_input_json is None):
            raise ValueError("recovered tool result and input must be provided together")
        if recovered_tool_result is not None and recovered_tool_input_json is not None:
            try:
                recovered_arguments = json.loads(recovered_tool_input_json)
            except json.JSONDecodeError as error:
                raise ValueError("persisted tool input is not valid JSON") from error
            if not isinstance(recovered_arguments, dict):
                raise ValueError("persisted tool input must be a JSON object")
            messages.append(
                _build_assistant_tool_calls_msg(
                    [
                        {
                            "id": recovered_tool_result.tool_call_id,
                            "name": recovered_tool_result.tool_name,
                            "arguments": recovered_arguments,
                        }
                    ]
                )
            )
            messages.append(
                _build_tool_result_msg(
                    recovered_tool_result.tool_call_id,
                    recovered_tool_result.content,
                )
            )
        tools = [
            *self.registry.to_openai_schemas(),
            {
                "type": "function",
                "function": {
                    "name": "complete_plan_step",
                    "description": "Finish the current Plan step with structured evidence.",
                    "parameters": PlanStepCompletion.model_json_schema(),
                },
            },
        ]
        invalid_terminal_responses = 0
        invalid_terminal_limit = self.settings.agent.reflection_max_attempts + 1

        for _ in range(self.settings.agent.max_tool_rounds):
            await self._raise_if_cancel_requested(request.context)
            response: LLMResponse = await self.router.completion(
                model=self.settings.llm.default_model,
                messages=messages,
                tools=tools,
            )
            if response.tool_calls:
                normalized_calls = self._normalize_tool_calls(response.tool_calls)
                if (
                    len(normalized_calls) == 1
                    and normalized_calls[0]["name"] == "complete_plan_step"
                ):
                    try:
                        return PlanStepCompletion.model_validate(
                            normalized_calls[0]["arguments"]
                        )
                    except ValidationError:
                        pass
                elif not any(
                    call["name"] == "complete_plan_step"
                    for call in normalized_calls
                ):
                    messages.append(
                        _build_assistant_tool_calls_msg(
                            normalized_calls,
                            response.reasoning_content,
                            reasoning_blocks=getattr(response, "reasoning_blocks", None),
                        )
                    )
                    outcomes = await self._execute_tool_batch(
                        normalized_calls,
                        context=request.context,
                        run_lease_handle=run_lease_handle,
                    )
                    if any(
                        outcome.result.status is ToolStatus.AWAITING_APPROVAL
                        for outcome in outcomes
                    ):
                        return ContinuationOutcome(
                            state=ContinuationState.AWAITING_USER,
                            detail="tool awaiting approval",
                        )
                    messages.extend(
                        _build_tool_result_msg(
                            outcome.call_id,
                            outcome.observation.content,
                            image_ref=_extract_image_ref(getattr(outcome.observation, "data", None)),
                        )
                        for outcome in outcomes
                    )
                    await self._after_tool_calls_evolution(
                        request.context, normalized_calls, messages, seen_skills
                    )
                    continue
            invalid_terminal_responses += 1
            if invalid_terminal_responses >= invalid_terminal_limit:
                break
            messages.append(
                {
                    "role": "system",
                    "content": (
                        "The previous response did not call complete_plan_step. "
                        "Call it exactly once with valid arguments."
                    ),
                }
            )

        return PlanStepCompletion(
            status="failed",
            summary="Step completion protocol was not satisfied",
            evidence=[],
            retryable=False,
        )

    # ------------------------------------------------------------------
    # non-streaming path
    # ------------------------------------------------------------------

    async def handle_message(
        self,
        user_input: str,
        *,
        context: TenantContext,
    ) -> Observation:
        try:
            # --- Skill handling ---
            user_msg = user_input

            if user_input.startswith("/"):
                parts = user_input[1:].split(None, 1)
                skill_name = parts[0]
                args = parts[1] if len(parts) > 1 else ""
                self.skill_manager.invoke(skill_name, args)
            else:
                self.skill_manager.process_message(user_msg)

            skill_prompts = self.skill_manager.get_active_skill_prompts()
            seen_skills = {name for name, _ in skill_prompts}
            await self._note_evolution_start(context)

            messages = await self._build_context(
                ContextRequest(
                    system_prompt=self._effective_system_prompt(),
                    user_input=user_msg,
                    context=context,
                    context_window_limit=self.settings.memory.context_window_limit,
                    skill_prompts=skill_prompts,
                )
            )
            next_turn_index = await self._next_turn_index(context)
            await self._save_chat_msg(context, "user", user_msg, next_turn_index)
            tools = self.registry.to_openai_schemas()
            max_rounds = self.settings.agent.max_tool_rounds
            controller = self._build_resilience_controller()

            for _ in range(max_rounds):
                await self._raise_if_cancel_requested(context)
                response: LLMResponse = await self.router.completion(
                    model=self.settings.llm.default_model,
                    messages=messages,
                    tools=tools,
                )

                if not response.tool_calls:
                    await self._save_chat_msg(
                        context,
                        "assistant",
                        response.content,
                        next_turn_index + 1,
                    )
                    return Observation(
                        type=ObservationType.USER_RESPONSE,
                        content=response.content,
                    )

                normalized_calls = self._normalize_tool_calls(response.tool_calls)
                if controller is not None:
                    call_decision = controller.observe_calls(normalized_calls)
                    if call_decision.action == ResilienceAction.REFLECT:
                        await self._note_evolution_signal(context, "reflect")
                        reflection = await self._attempt_reflection(
                            messages,
                            call_decision.reason,
                            before_model=lambda: self._raise_if_cancel_requested(context),
                        )
                        if reflection is None:
                            await self._note_evolution_signal(context, "terminate")
                            break
                        controller.mark_reflection_used()
                        messages.append(self._build_reflection_feedback_msg(reflection))
                        continue
                    if call_decision.action == ResilienceAction.TERMINATE:
                        await self._note_evolution_signal(context, "terminate")
                        break

                assistant_msg = _build_assistant_tool_calls_msg(
                    normalized_calls,
                    response.reasoning_content,
                    reasoning_blocks=getattr(response, "reasoning_blocks", None),
                )
                messages.append(assistant_msg)
                outcomes = await self._execute_tool_batch(normalized_calls, context=context)
                result_contents = [outcome.observation.content for outcome in outcomes]

                for outcome in outcomes:
                    messages.append(
                        _build_tool_result_msg(
                            outcome.call_id,
                            outcome.observation.content,
                            image_ref=_extract_image_ref(getattr(outcome.observation, "data", None)),
                        )
                    )
                    await self.remember(context, outcome.observation.content, "tool_result")
                await self._after_tool_calls_evolution(context, normalized_calls, messages, seen_skills)

                if controller is not None:
                    result_decision = controller.observe_results(result_contents)
                    if result_decision.action == ResilienceAction.REFLECT:
                        await self._note_evolution_signal(context, "reflect")
                        reflection = await self._attempt_reflection(
                            messages,
                            result_decision.reason,
                            before_model=lambda: self._raise_if_cancel_requested(context),
                        )
                        if reflection is None:
                            await self._note_evolution_signal(context, "terminate")
                            break
                        controller.mark_reflection_used()
                        messages.append(self._build_reflection_feedback_msg(reflection))
                        continue
                    if result_decision.action == ResilienceAction.TERMINATE:
                        await self._note_evolution_signal(context, "terminate")
                        break

            # Max rounds exceeded — force a final summary without tools
            logger.warning(
                "max tool rounds (%d) exceeded for session=%s, forcing final summary with %d messages",
                max_rounds, context.session_id, len(messages),
            )
            try:
                full_text = await self._generate_final_summary(
                    messages,
                    self._collect_completion_text_response,
                    before_model=lambda: self._raise_if_cancel_requested(context),
                )
                await self._save_chat_msg(context, "assistant", full_text, next_turn_index + 1)
                return Observation(
                    type=ObservationType.USER_RESPONSE,
                    content=full_text,
                )
            except PlanCancellationRequested:
                raise
            except Exception:
                logger.exception("final summary failed")
                return Observation(
                    type=ObservationType.ERROR,
                    content="I wasn't able to complete this task within the allowed rounds.",
                )
        finally:
            if self.state != AgentState.IDLE:
                try:
                    await self.transition(AgentState.IDLE, context=context)
                except BaseException:
                    logger.exception("failed to reset agent state after non-stream run termination")

    # ------------------------------------------------------------------
    # streaming path
    # ------------------------------------------------------------------

    @staticmethod
    def _contains_dsml_tool_markup(text: str) -> bool:
        return "<｜｜DSML｜｜" in text

    @staticmethod
    def _strip_dsml_tool_markup(text: str) -> str:
        cleaned = DSML_TOOLCALL_PATTERN.sub("", text)
        cleaned = DSML_TAG_PATTERN.sub("", cleaned)
        return cleaned.strip()

    async def _collect_completion_text_response(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str | None = None,
        fallback_models: list[str] | None = None,
    ) -> str:
        kwargs: dict[str, Any] = {}
        if fallback_models is not None and self._method_accepts_kwarg(self.router.completion, "fallback_models"):
            kwargs["fallback_models"] = fallback_models
        response = await self.router.completion(
            model=model or self.settings.llm.default_model,
            messages=messages,
            tools=None,
            **kwargs,
        )
        return response.content

    async def _collect_plain_text_response(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str | None = None,
        fallback_models: list[str] | None = None,
    ) -> str:
        full_text = ""
        reasoning_text = ""
        kwargs: dict[str, Any] = {}
        if fallback_models is not None and self._method_accepts_kwarg(self.router.stream_completion, "fallback_models"):
            kwargs["fallback_models"] = fallback_models
        async for event in self.router.stream_completion(
            model=model or self.settings.llm.default_model,
            messages=messages,
            tools=None,
            **kwargs,
        ):
            if event["type"] == "token":
                full_text += event["content"]
            elif event["type"] == "reasoning":
                reasoning_text += event["content"]
        return full_text or reasoning_text

    @staticmethod
    def _method_accepts_kwarg(fn: Any, kwarg: str) -> bool:
        try:
            sig = inspect.signature(fn)
        except (TypeError, ValueError):
            return False
        if kwarg in sig.parameters:
            return True
        return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())

    @staticmethod
    def _mcp_prefix(server_name: str) -> str:
        sanitized = "".join(c if c.isalnum() or c in ("_", "-") else "_" for c in server_name)
        return f"mcp__{sanitized}__"

    @classmethod
    def _filter_tools_for_disabled_mcp(
        cls,
        tools: list[dict],
        disabled_mcp_servers: set[str] | None,
    ) -> list[dict]:
        if not disabled_mcp_servers:
            return tools
        prefixes = tuple(cls._mcp_prefix(name) for name in disabled_mcp_servers)
        return [
            tool
            for tool in tools
            if not str(tool.get("function", {}).get("name", "")).startswith(prefixes)
        ]

    async def _generate_final_summary(
        self,
        messages: list[dict[str, Any]],
        collect_response: Callable[
            [list[dict[str, Any]]],
            Awaitable[str],
        ],
        *,
        before_model: Callable[[], Awaitable[None]] | None = None,
    ) -> str:
        if before_model is not None:
            await before_model()
        full_text = await collect_response(messages)
        if self._contains_dsml_tool_markup(full_text):
            logger.warning(
                "DSML tool markup detected in forced final summary, retrying with stricter plain-text prompt"
            )
            retry_messages = [
                {"role": "system", "content": FINAL_SUMMARY_PLAIN_TEXT_PROMPT},
                *messages,
            ]
            if before_model is not None:
                await before_model()
            retry_text = await collect_response(retry_messages)
            full_text = retry_text or full_text
        return self._strip_dsml_tool_markup(full_text)

    async def handle_message_stream(
        self,
        user_input: str,
        *,
        context: TenantContext,
        run_lease: RunLease | None = None,
        run_lease_handle: RunLeaseHandle | None = None,
        workflow_continuation=None,
        workflow_recovery=None,
        persisted_user_turn_index: int | None = None,
        model: str | None = None,
        fallback_models: list[str] | None = None,
        disabled_mcp_servers: set[str] | None = None,
        disabled_skills: set[str] | None = None,
        pinned_context: list[tuple[str, str]] | None = None,
        pinned_ref_summaries: list[dict[str, Any]] | None = None,
        pinned_skills: list[str] | None = None,
        custom_instructions: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        del run_lease, workflow_recovery
        logger.info("handle_message_stream: %r", user_input[:80])
        effective_model = model or self.settings.llm.default_model

        try:
            await self.transition(AgentState.THINKING, context=context)

            # --- Skill handling ---
            user_msg = user_input
            blocked_skills = disabled_skills or set()

            if user_input.startswith("/"):
                parts = user_input[1:].split(None, 1)
                skill_name = parts[0]
                args = parts[1] if len(parts) > 1 else ""
                if skill_name not in blocked_skills:
                    body = self.skill_manager.invoke(skill_name, args)
                    if body is not None:
                        yield {"type": "skill", "name": skill_name, "active": True}
            else:
                activated = [
                    s
                    for s in self.skill_manager.process_message(user_msg)
                    if s.name not in blocked_skills
                ]
                for s in activated:
                    yield {"type": "skill", "name": s.name, "active": True}

            for skill_name in pinned_skills or []:
                if skill_name not in blocked_skills:
                    body = self.skill_manager.invoke(skill_name, "")
                    if body is not None:
                        yield {"type": "skill", "name": skill_name, "active": True}

            skill_prompts = [
                (name, body)
                for name, body in self.skill_manager.get_active_skill_prompts()
                if name not in blocked_skills
            ]
            seen_skills = {name for name, _ in skill_prompts}
            await self._note_evolution_start(context)

            messages, context_report = await self._build_context_with_report(
                ContextRequest(
                    system_prompt=self._effective_system_prompt(),
                    user_input=user_msg,
                    context=context,
                    context_window_limit=self.settings.memory.context_window_limit,
                    skill_prompts=skill_prompts,
                    pinned_context=list(pinned_context or []),
                    custom_instructions=custom_instructions,
                )
            )
            recalled_items = list(getattr(context_report, "recalled_items", ()) or ())
            recalled_memories = [item for item in recalled_items if item.get("kind") == "memory"]
            recalled_knowledge = [item for item in recalled_items if item.get("kind") == "knowledge"]
            pinned_list = list(pinned_ref_summaries or [])
            if pinned_list or recalled_memories or recalled_knowledge:
                yield {
                    "type": "context_recall",
                    "data": {
                        "pinned": pinned_list,
                        "memories": recalled_memories,
                        "knowledge": recalled_knowledge,
                    },
                }
            next_turn_index = (
                persisted_user_turn_index
                if persisted_user_turn_index is not None
                else await self._next_turn_index(context)
            )
            if persisted_user_turn_index is None:
                await self._save_chat_msg(context, "user", user_msg, next_turn_index)
            tools = self._filter_tools_for_disabled_mcp(
                self.registry.to_openai_schemas(),
                disabled_mcp_servers,
            )
            max_rounds = self.settings.agent.max_tool_rounds
            controller = self._build_resilience_controller()

            for round_num in range(max_rounds):
                logger.info("round %d/%d, messages=%d", round_num + 1, max_rounds, len(messages))
                for i, msg in enumerate(messages):
                    logger.info("  msg[%d] role=%s tc=%s", i, msg.get("role"), bool(msg.get("tool_calls")))
                full_text = ""
                reasoning_text = ""
                handled_tool_calls = False
                reflect_requested = False
                terminate_requested = False

                try:
                    await self._raise_if_cancel_requested(context)
                    stream_kwargs: dict[str, Any] = {}
                    if fallback_models is not None and self._method_accepts_kwarg(
                        self.router.stream_completion,
                        "fallback_models",
                    ):
                        stream_kwargs["fallback_models"] = fallback_models
                    async for event in self.router.stream_completion(
                        model=effective_model,
                        messages=messages,
                        tools=tools,
                        **stream_kwargs,
                    ):
                        if event["type"] == "token":
                            full_text += event["content"]
                            yield event

                        elif event["type"] == "reasoning":
                            reasoning_text += event["content"]
                            yield event

                        elif event["type"] == "tool_calls":
                            tc_names = [tc["name"] for tc in event["calls"]]
                            logger.info(
                                "round %d/%d tool_calls=%s reasoning=%s",
                                round_num + 1, max_rounds, tc_names,
                                event.get("reasoning_content", "")[:120],
                            )
                            reasoning = event.get("reasoning_content", "")
                            normalized_calls = self._normalize_tool_calls(event["calls"])
                            if controller is not None:
                                call_decision = controller.observe_calls(normalized_calls)
                                if call_decision.action == ResilienceAction.REFLECT:
                                    await self._note_evolution_signal(context, "reflect")
                                    reflection = await self._attempt_reflection(
                                        messages,
                                        call_decision.reason,
                                        before_model=lambda: self._raise_if_cancel_requested(context),
                                    )
                                    if reflection is None:
                                        await self._note_evolution_signal(context, "terminate")
                                        terminate_requested = True
                                        break
                                    controller.mark_reflection_used()
                                    messages.append(
                                        self._build_reflection_feedback_msg(reflection)
                                    )
                                    yield {
                                        "type": "state",
                                        "name": "reflection",
                                        "content": reflection,
                                    }
                                    reflect_requested = True
                                    break
                                if call_decision.action == ResilienceAction.TERMINATE:
                                    await self._note_evolution_signal(context, "terminate")
                                    terminate_requested = True
                                    break

                            for call in normalized_calls:
                                yield {
                                    "type": "tool_call",
                                    "call_id": call["id"],
                                    "name": call["name"],
                                    "arguments": call["arguments"],
                                }

                            tool_calls_msg = _build_assistant_tool_calls_msg(
                                normalized_calls,
                                reasoning,
                                reasoning_blocks=event.get("reasoning_blocks"),
                            )
                            messages.append(tool_calls_msg)
                            outcomes = await self._execute_tool_batch(
                                normalized_calls,
                                context=context,
                                run_lease_handle=run_lease_handle,
                            )
                            result_contents: list[str] = []

                            for outcome in outcomes:
                                if outcome.result.status is ToolStatus.AWAITING_APPROVAL:
                                    yield {
                                        "type": "done",
                                        "content": "",
                                        "data": {
                                            "state": ContinuationState.AWAITING_USER.value,
                                            "detail": "tool awaiting approval",
                                        },
                                    }
                                    return
                                yield {
                                    "type": "tool_result",
                                    "call_id": outcome.call_id,
                                    "name": outcome.name,
                                    "content": outcome.observation.content,
                                }

                                result_contents.append(outcome.observation.content)
                                messages.append(
                                    _build_tool_result_msg(
                                        outcome.call_id,
                                        outcome.observation.content,
                                        image_ref=_extract_image_ref(getattr(outcome.observation, "data", None)),
                                    )
                                )
                                await self.remember(context, outcome.observation.content, "tool_result")
                            for skill_name in await self._after_tool_calls_evolution(
                                context, normalized_calls, messages, seen_skills, blocked_skills=blocked_skills
                            ):
                                yield {"type": "skill", "name": skill_name, "active": True}

                            if controller is not None:
                                result_decision = controller.observe_results(result_contents)
                                if result_decision.action == ResilienceAction.REFLECT:
                                    await self._note_evolution_signal(context, "reflect")
                                    reflection = await self._attempt_reflection(
                                        messages,
                                        result_decision.reason,
                                        before_model=lambda: self._raise_if_cancel_requested(context),
                                    )
                                    if reflection is None:
                                        await self._note_evolution_signal(context, "terminate")
                                        terminate_requested = True
                                    else:
                                        controller.mark_reflection_used()
                                        messages.append(
                                            self._build_reflection_feedback_msg(reflection)
                                        )
                                        yield {
                                            "type": "state",
                                            "name": "reflection",
                                            "content": reflection,
                                        }
                                        reflect_requested = True
                                elif result_decision.action == ResilienceAction.TERMINATE:
                                    await self._note_evolution_signal(context, "terminate")
                                    terminate_requested = True

                            handled_tool_calls = True
                            break  # tool_calls handled, continue outer loop

                    else:
                        # No tool_calls — pure text response.
                        # DeepSeek thinking mode may emit only reasoning_content with no
                        # content deltas; use reasoning as the visible text in that case.
                        if not full_text and reasoning_text:
                            full_text = reasoning_text
                            yield {"type": "token", "content": full_text}
                        logger.info("streaming complete, text_len=%d", len(full_text))
                        await self._persist_stream_assistant_output(
                            context=context,
                            content=full_text,
                            turn_index=next_turn_index + 1,
                            run_lease_handle=run_lease_handle,
                            workflow_continuation=workflow_continuation,
                        )
                        await self.transition(AgentState.FINISHED, context=context)
                        yield {"type": "done", "content": full_text, "data": {}}
                        return

                except (TimeoutError, httpx.ReadTimeout) as exc:
                    logger.error(
                        "stream timeout round=%d/%d session=%s input=%r",
                        round_num + 1, max_rounds, context.session_id, user_input[:200],
                    )
                    yield {
                        "type": "error",
                        "content": f"Request timed out: {exc}",
                    }
                    return

                if terminate_requested:
                    break
                if reflect_requested or handled_tool_calls:
                    continue

            # Max rounds exceeded — force a final summary without tools
            logger.warning(
                "max tool rounds (%d) exceeded for session=%s, forcing final summary with %d messages",
                max_rounds, context.session_id, len(messages),
            )
            try:
                full_text = await self._generate_final_summary(
                    messages,
                    lambda msgs: self._collect_plain_text_response(
                        msgs,
                        model=effective_model,
                        fallback_models=fallback_models,
                    ),
                    before_model=lambda: self._raise_if_cancel_requested(context),
                )
            except PlanCancellationRequested:
                raise
            except Exception:
                logger.exception("final summary failed")
                yield {
                    "type": "done",
                    "content": "I wasn't able to complete this task within the allowed rounds.",
                    "data": {},
                }
                return
            if full_text:
                await self._persist_stream_assistant_output(
                    context=context,
                    content=full_text,
                    turn_index=next_turn_index + 1,
                    run_lease_handle=run_lease_handle,
                    workflow_continuation=workflow_continuation,
                )
                yield {"type": "token", "content": full_text}
            yield {"type": "done", "content": full_text, "data": {}}
        finally:
            if self.state != AgentState.IDLE:
                try:
                    await self.transition(AgentState.IDLE, context=context)
                except BaseException:
                    logger.exception("failed to reset agent state after run termination")

    async def resume_recovery(
        self,
        *,
        context: TenantContext,
        run_lease_handle: RunLeaseHandle,
        workflow_continuation,
        recovered_tool_result: PersistedToolResult | None = None,
        recovered_tool_input_json: str | None = None,
    ) -> ContinuationOutcome:
        messages = [{"role": "system", "content": self._effective_system_prompt()}]
        chat_entries = list(
            reversed(
                await self.memory.recent(context, limit=500, entry_type="chat_message")
            )
        )
        last_turn_index = 0
        for entry in chat_entries:
            if entry.role not in {"user", "assistant"}:
                continue
            messages.append({"role": entry.role, "content": entry.content})
            last_turn_index = max(last_turn_index, entry.turn_index)

        if recovered_tool_result is not None and recovered_tool_input_json is not None:
            try:
                tool_arguments = json.loads(recovered_tool_input_json)
            except json.JSONDecodeError as error:
                raise ValueError("persisted tool input is not valid JSON") from error
            messages.append(
                _build_assistant_tool_calls_msg(
                    [
                        {
                            "id": recovered_tool_result.tool_call_id,
                            "name": recovered_tool_result.tool_name,
                            "arguments": tool_arguments,
                        }
                    ]
                )
            )
            messages.append(
                _build_tool_result_msg(
                    recovered_tool_result.tool_call_id,
                    recovered_tool_result.content,
                )
            )

        return await self._continue_from_messages(
            messages,
            context=context,
            run_lease_handle=run_lease_handle,
            workflow_continuation=workflow_continuation,
            next_turn_index=last_turn_index,
        )

    async def _next_turn_index(self, context: TenantContext) -> int:
        if context.session_id is None:
            raise ValueError("session_id is required for chat messages")
        recent = await self.memory.recent(context, limit=1, entry_type="chat_message")
        return (recent[0].turn_index + 1) if recent else 1

    async def _save_chat_msg(
        self,
        context: TenantContext,
        role: Literal["user", "assistant"],
        content: str,
        turn_index: int,
    ) -> None:
        if context.session_id is None:
            raise ValueError("session_id is required for chat messages")
        await self.memory.save(
            context,
            MemoryEntry(
                content=content,
                type="chat_message",
                role=role,
                session_id=context.session_id,
                turn_index=turn_index,
            ),
        )

    async def _persist_stream_assistant_output(
        self,
        *,
        context: TenantContext,
        content: str,
        turn_index: int,
        run_lease_handle: RunLeaseHandle | None,
        workflow_continuation,
    ) -> None:
        if workflow_continuation is not None and run_lease_handle is not None:
            await workflow_continuation.persist_assistant_output(
                context=context,
                run_lease_handle=run_lease_handle,
                content=content,
                turn_index=turn_index,
            )
            return
        await self._save_chat_msg(
            context,
            "assistant",
            content,
            turn_index,
        )

    async def _continue_from_messages(
        self,
        messages: list[dict[str, Any]],
        *,
        context: TenantContext,
        run_lease_handle: RunLeaseHandle,
        workflow_continuation,
        next_turn_index: int,
    ) -> ContinuationOutcome:
        tools = self.registry.to_openai_schemas()
        controller = self._build_resilience_controller()
        max_rounds = self.settings.agent.max_tool_rounds
        seen_skills = {name for name, _ in self.skill_manager.get_active_skill_prompts()}
        await self._note_evolution_start(context)

        for _ in range(max_rounds):
            await self._raise_if_cancel_requested(context)
            response: LLMResponse = await self.router.completion(
                model=self.settings.llm.default_model,
                messages=messages,
                tools=tools,
            )

            if not response.tool_calls:
                await self._persist_stream_assistant_output(
                    context=context,
                    content=response.content,
                    turn_index=next_turn_index + 1,
                    run_lease_handle=run_lease_handle,
                    workflow_continuation=workflow_continuation,
                )
                return ContinuationOutcome(
                    state=ContinuationState.COMPLETED,
                    assistant_content=response.content,
                )

            normalized_calls = self._normalize_tool_calls(response.tool_calls)
            if controller is not None:
                call_decision = controller.observe_calls(normalized_calls)
                if call_decision.action is ResilienceAction.TERMINATE:
                    await self._note_evolution_signal(context, "terminate")
                    break

            messages.append(
                _build_assistant_tool_calls_msg(
                    normalized_calls,
                    response.reasoning_content,
                    reasoning_blocks=getattr(response, "reasoning_blocks", None),
                )
            )
            outcomes = await self._execute_tool_batch(
                normalized_calls,
                context=context,
                run_lease_handle=run_lease_handle,
            )
            for outcome in outcomes:
                if outcome.result.status is ToolStatus.AWAITING_APPROVAL:
                    return ContinuationOutcome(
                        state=ContinuationState.AWAITING_USER,
                        detail="tool awaiting approval",
                    )
                messages.append(
                    _build_tool_result_msg(
                        outcome.call_id,
                        outcome.observation.content,
                        image_ref=_extract_image_ref(getattr(outcome.observation, "data", None)),
                    )
                )
                await self.remember(context, outcome.observation.content, "tool_result")
            await self._after_tool_calls_evolution(context, normalized_calls, messages, seen_skills)

        full_text = await self._generate_final_summary(
            messages,
            self._collect_completion_text_response,
            before_model=lambda: self._raise_if_cancel_requested(context),
        )
        await self._persist_stream_assistant_output(
            context=context,
            content=full_text,
            turn_index=next_turn_index + 1,
            run_lease_handle=run_lease_handle,
            workflow_continuation=workflow_continuation,
        )
        return ContinuationOutcome(
            state=ContinuationState.COMPLETED,
            assistant_content=full_text,
        )
