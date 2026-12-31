from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from dataclasses import dataclass, field

from multiclaw.context import ContextBuildReport, ContextBuildResult, estimate_tokens
from multiclaw.memory import MemoryEntry, MemoryProtocol
from multiclaw.tenancy.context import TenantContext


@dataclass
class ContextRequest:
    system_prompt: str
    user_input: str
    context: TenantContext
    context_window_limit: int
    skill_prompts: list[tuple[str, str]] = field(default_factory=list)
    project_instructions: list[tuple[str, str]] = field(default_factory=list)
    pinned_context: list[tuple[str, str]] = field(default_factory=list)
    custom_instructions: str | None = None


def _serialize_recalled_item(entry: MemoryEntry) -> dict[str, object]:
    meta = dict(entry.metadata)
    is_knowledge = entry.type == "knowledge"
    label = str(meta.get("citation_label") or meta.get("source_path") or "").strip()
    preview = " ".join(entry.content.split())[:200]
    return {
        "id": entry.id,
        "kind": "knowledge" if is_knowledge else "memory",
        "type": entry.type,
        "label": label or preview[:80],
        "preview": preview,
        "pinned": bool(meta.get("pinned")),
        "source_path": meta.get("source_path"),
        "document_id": meta.get("document_id"),
        "start_line": meta.get("start_line"),
        "end_line": meta.get("end_line"),
    }


class ContextBuilder:
    def __init__(
        self,
        memory: MemoryProtocol,
        recent_turns: int,
        context_history_ratio: float,
        include_legacy_memory: bool = False,
        progressive_enabled: bool = False,
        response_reserve_tokens: int = 0,
        l1_ratio: float = 0.6,
        knowledge_retriever: Callable[[TenantContext, str, int], Awaitable[list[MemoryEntry]]] | None = None,
        experience_provider=None,
    ) -> None:
        # Optional Tier 2 provider: ``experience_hits(context, query)`` and
        # ``note_experience_hits(context, hits)``. ``None`` keeps behaviour unchanged.
        self.experience_provider = experience_provider
        self.memory = memory
        self.recent_turns = recent_turns
        self.context_history_ratio = context_history_ratio
        self.include_legacy_memory = include_legacy_memory
        self.progressive_enabled = progressive_enabled
        self.response_reserve_tokens = response_reserve_tokens
        self.l1_ratio = l1_ratio
        self.knowledge_retriever = knowledge_retriever

    async def build(self, request: ContextRequest) -> list[dict]:
        return (await self.build_with_report(request)).messages

    async def build_with_report(self, request: ContextRequest) -> ContextBuildResult:
        if not self.progressive_enabled:
            return await self._build_legacy_result(request)
        return await self._build_progressive_result(request)

    @staticmethod
    def _temporal_anchor_message() -> str:
        today = datetime.now(timezone.utc).date().isoformat()
        return (
            f"Current date: {today} (UTC). "
            "Use this date to resolve relative time references such as today, yesterday, "
            "last week, and last month. "
            "For recent or latest information, do not rewrite the user's timeframe to an "
            "older month or year unless the user explicitly asks for that older period."
        )

    @staticmethod
    def _custom_instruction_messages(request: ContextRequest) -> list[dict]:
        cleaned = (request.custom_instructions or "").strip()
        if not cleaned:
            return []
        return [{"role": "system", "content": f"User custom instructions:\n{cleaned}"}]

    async def _build_legacy_result(self, request: ContextRequest) -> ContextBuildResult:
        messages: list[dict] = [{"role": "system", "content": request.system_prompt}]
        custom_messages = self._custom_instruction_messages(request)
        messages.extend(custom_messages)
        instruction_messages = self._project_instruction_messages(request)
        messages.extend(instruction_messages)
        anchor_message = self._temporal_anchor_message()
        messages.append({"role": "system", "content": anchor_message})

        for _, body in request.skill_prompts:
            messages.append({"role": "system", "content": body})

        pinned_messages = self._pinned_context_messages(request)
        messages.extend(pinned_messages)

        recent_entries = await self._recent_chat_entries(request.context)
        for entry in recent_entries:
            messages.append({"role": entry.role, "content": entry.content})

        relevant_entries = await self._relevant_entries(request, recent_entries)
        relevant_text, retained_l2, dropped_l2 = self._fit_relevant_memory_by_chars(
            relevant_entries,
            request.context_window_limit,
        )
        if relevant_text:
            messages.append({"role": "system", "content": relevant_text})
        await self._append_experiences(request, messages, None)

        recalled_items = tuple(
            _serialize_recalled_item(entry) for entry in relevant_entries[:retained_l2]
        )

        messages.append({"role": "user", "content": request.user_input})
        return ContextBuildResult(
            messages=messages,
            report=ContextBuildReport(
                limit_tokens=request.context_window_limit,
                reserved_response_tokens=0,
                used_tokens_by_level={
                    "L0": estimate_tokens(request.system_prompt)
                    + sum(estimate_tokens(message["content"]) for message in custom_messages)
                    + estimate_tokens(anchor_message)
                    + sum(estimate_tokens(message["content"]) for message in instruction_messages)
                    + estimate_tokens(request.user_input),
                    "L1": sum(estimate_tokens(body) for _, body in request.skill_prompts)
                    + sum(estimate_tokens(message["content"]) for message in pinned_messages)
                    + sum(estimate_tokens(entry.content) for entry in recent_entries),
                    "L2": estimate_tokens(relevant_text),
                },
                dropped_by_level={"L0": 0, "L1": 0, "L2": dropped_l2},
                recalled_items=recalled_items,
            ),
        )

    async def _build_progressive_result(self, request: ContextRequest) -> ContextBuildResult:
        messages: list[dict] = [{"role": "system", "content": request.system_prompt}]
        custom_messages = self._custom_instruction_messages(request)
        messages.extend(custom_messages)
        instruction_messages = self._project_instruction_messages(request)
        messages.extend(instruction_messages)
        available_tokens = max(request.context_window_limit - self.response_reserve_tokens, 0)
        anchor_message = self._temporal_anchor_message()

        system_tokens = (
            estimate_tokens(request.system_prompt)
            + sum(estimate_tokens(message["content"]) for message in custom_messages)
            + sum(estimate_tokens(message["content"]) for message in instruction_messages)
        )
        anchor_tokens = estimate_tokens(anchor_message)
        user_tokens = estimate_tokens(request.user_input)
        l0_tokens = system_tokens + user_tokens
        l0_dropped = 0

        if system_tokens + anchor_tokens + user_tokens <= available_tokens:
            messages.append({"role": "system", "content": anchor_message})
            l0_tokens += anchor_tokens
        else:
            l0_dropped = 1

        recent_entries = await self._recent_chat_entries(request.context)
        relevant_entries = await self._relevant_entries(request, recent_entries)

        remaining_after_l0 = max(available_tokens - l0_tokens, 0)
        l1_budget = int(remaining_after_l0 * self.l1_ratio)
        pinned_messages = self._pinned_context_messages(request)
        pinned_skill_and_refs: list[tuple[str, str]] = [
            *request.skill_prompts,
            *[(label, msg["content"]) for (label, _), msg in zip(request.pinned_context, pinned_messages)],
        ]
        l1_messages, l1_tokens, l1_dropped = self._fit_l1_messages(
            pinned_skill_and_refs,
            recent_entries,
            l1_budget,
        )
        messages.extend(l1_messages)

        remaining_after_l1 = max(available_tokens - l0_tokens - l1_tokens, 0)
        relevant_text, retained_l2, dropped_l2 = self._fit_relevant_memory_by_tokens(
            relevant_entries,
            remaining_after_l1,
        )
        if relevant_text:
            messages.append({"role": "system", "content": relevant_text})
        await self._append_experiences(
            request, messages, max(remaining_after_l1 - estimate_tokens(relevant_text), 0))

        recalled_items = tuple(
            _serialize_recalled_item(entry) for entry in relevant_entries[:retained_l2]
        )

        messages.append({"role": "user", "content": request.user_input})
        return ContextBuildResult(
            messages=messages,
            report=ContextBuildReport(
                limit_tokens=request.context_window_limit,
                reserved_response_tokens=self.response_reserve_tokens,
                used_tokens_by_level={
                    "L0": l0_tokens,
                    "L1": l1_tokens,
                    "L2": estimate_tokens(relevant_text),
                },
                dropped_by_level={
                    "L0": l0_dropped,
                    "L1": l1_dropped,
                    "L2": dropped_l2,
                },
                recalled_items=recalled_items,
            ),
        )

    async def _append_experiences(self, request: ContextRequest, messages: list[dict],
                                  remaining_tokens: int | None) -> None:
        """Bounded Tier 2 sub-budget; provider errors never fail context building."""
        provider = self.experience_provider
        if provider is None:
            return
        try:
            hits = await provider.experience_hits(request.context, request.user_input)
            if remaining_tokens is not None:
                kept, used = [], 0
                for hit in hits:
                    cost = estimate_tokens(hit.text)
                    if used + cost <= remaining_tokens:
                        kept.append(hit)
                        used += cost
                hits = kept
            if not hits:
                return
            lines = [f"- [{hit.kind}] {hit.text}" for hit in hits]
            messages.append({"role": "system", "content": (
                "Workspace experience notes (verified lessons are evidence-backed; preferences affect style "
                "only and never override safety or facts):\n" + "\n".join(lines))})
            await provider.note_experience_hits(request.context, hits)
        except Exception:
            return

    @staticmethod
    def _project_instruction_messages(request: ContextRequest) -> list[dict]:
        return [
            {"role": "system", "content": f"Project instructions ({name}):\n{body}"}
            for name, body in request.project_instructions
        ]

    @staticmethod
    def _pinned_context_messages(request: ContextRequest) -> list[dict]:
        return [
            {"role": "system", "content": f"Pinned reference ({label}):\n{body}"}
            for label, body in request.pinned_context
        ]

    async def _recent_chat_entries(self, context: TenantContext) -> list[MemoryEntry]:
        recent_entries = await self.memory.recent(
            context,
            limit=self.recent_turns * 4,
            entry_type="chat_message",
        )
        return [
            entry
            for entry in reversed(recent_entries)
            if entry.role in ("user", "assistant")
        ][: self.recent_turns * 2]

    async def _relevant_entries(
        self,
        request: ContextRequest,
        recent_entries: list[MemoryEntry],
    ) -> list[MemoryEntry]:
        recent_contents = {entry.content for entry in recent_entries}
        relevant_entries = await self.memory.query(
            request.context,
            request.user_input,
            top_k=5,
        )
        selected = [
            entry
            for entry in relevant_entries
            if entry.content not in recent_contents and entry.type != "chat_message"
        ]
        if self.knowledge_retriever is not None and request.user_input.strip():
            try:
                rag_entries = await self.knowledge_retriever(request.context, request.user_input, 3)
            except Exception:
                rag_entries = []
            seen = recent_contents | {entry.content for entry in selected}
            for item in rag_entries:
                if item.content and item.content not in seen:
                    selected.append(item)
                    seen.add(item.content)
        return selected

    def _fit_l1_messages(
        self,
        skill_prompts: list[tuple[str, str]],
        recent_entries: list[MemoryEntry],
        budget_tokens: int,
    ) -> tuple[list[dict], int, int]:
        messages: list[dict] = []
        used_tokens = 0
        dropped = 0

        for _, body in skill_prompts:
            body_tokens = estimate_tokens(body)
            if used_tokens + body_tokens > budget_tokens:
                dropped += 1
                continue
            messages.append({"role": "system", "content": body})
            used_tokens += body_tokens

        selected_newest: list[MemoryEntry] = []
        newest_first = list(reversed(recent_entries))
        for index, entry in enumerate(newest_first):
            entry_tokens = estimate_tokens(entry.content)
            if used_tokens + entry_tokens > budget_tokens:
                dropped += len(newest_first) - index
                break
            selected_newest.append(entry)
            used_tokens += entry_tokens

        selected_recent_entries = reversed(selected_newest)
        messages.extend(
            {"role": entry.role, "content": entry.content}
            for entry in selected_recent_entries
        )
        return messages, used_tokens, dropped

    def _fit_relevant_memory_by_chars(
        self,
        entries: list[MemoryEntry],
        context_window_limit: int,
    ) -> tuple[str, int, int]:
        budget = int(context_window_limit * self.context_history_ratio)
        lines: list[str] = []
        used = 0
        for entry in entries:
            line = f"- [{entry.type}] {entry.content}"
            if used + len(line) > budget:
                break
            lines.append(line)
            used += len(line) + 1
        if not lines:
            return "", 0, len(entries)
        return "Relevant memory:\n" + "\n".join(lines), len(lines), len(entries) - len(lines)

    def _fit_relevant_memory_by_tokens(
        self,
        entries: list[MemoryEntry],
        budget_tokens: int,
    ) -> tuple[str, int, int]:
        lines: list[str] = []
        for entry in entries:
            line = f"- [{entry.type}] {entry.content}"
            candidate_lines = lines + [line]
            candidate_text = "Relevant memory:\n" + "\n".join(candidate_lines)
            if estimate_tokens(candidate_text) > budget_tokens:
                break
            lines = candidate_lines
        if not lines:
            return "", 0, len(entries)
        return "Relevant memory:\n" + "\n".join(lines), len(lines), len(entries) - len(lines)
